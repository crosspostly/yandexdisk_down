import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from playwright.async_api import async_playwright

BASE = Path(__file__).parent
PUBLIC_KEY = "ntAqmlpp6ioPVywDYRThPJhkGcG0mFzDQfSf50IqzbKP/46M7v04qbHCiVLmKmfTq/J6bpmRyOJonT3VoXnDag=="
SHARE_URL = "https://disk.yandex.ru/d/beInAQoCrQaCQQ"
OUT_DIR = BASE / "videos_out"
SEG_ROOT = BASE / "segments_tmp"
MANIFEST = BASE / "hls_manifest.jsonl"
FFMPEG = Path(os.environ.get("FFMPEG_PATH", "ffmpeg"))

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"

OUT_DIR.mkdir(exist_ok=True)
SEG_ROOT.mkdir(exist_ok=True)


def log(msg):
    print(msg, flush=True)


def free_space_gb(path: Path) -> float:
    total, used, free = shutil.disk_usage(path)
    return free / (1024 ** 3)


def list_all_videos():
    """Список всех mp4 из двух папок через публичный API."""
    items = []
    for folder in ["1 день", "2 день"]:
        api = (
            "https://cloud-api.yandex.net/v1/disk/public/resources"
            f"?public_key={urllib.parse.quote(PUBLIC_KEY)}"
            f"&path={urllib.parse.quote('/' + folder)}&limit=100"
        )
        req = urllib.request.Request(api, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.loads(r.read().decode())
        for it in data.get("_embedded", {}).get("items", []):
            if it["type"] == "file" and it.get("mime_type") == "video/mp4":
                items.append({"folder": folder, "name": it["name"], "path": it["path"], "size": it["size"]})
    return items


def fetch(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def parse_variant_playlist(text, base_url):
    segs = []
    total = 0.0
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXTINF:"):
            try:
                total += float(line.split(":")[1].split(",")[0])
            except Exception:
                pass
        elif line and not line.startswith("#"):
            segs.append(urllib.parse.urljoin(base_url, line))
    return segs, total


def pick_best_variant(master_text, master_url):
    best_url, best_bw = None, -1
    bw = 0
    for line in master_text.splitlines():
        if line.startswith("#EXT-X-STREAM-INF"):
            bw = 0
            for part in line.split(","):
                p = part.strip()
                if p.startswith("BANDWIDTH="):
                    try:
                        bw = int(p.split("=", 1)[1])
                    except Exception:
                        pass
        elif line.strip() and not line.startswith("#"):
            if bw > best_bw:
                best_bw = bw
                best_url = urllib.parse.urljoin(master_url, line.strip())
    return best_url


def download_segment(url, dest, attempts=4):
    for i in range(attempts):
        try:
            data = fetch(url, timeout=120)
            if data[:1] == b"G" or data[:4] == b"ftyp":
                dest.write_bytes(data)
                return len(data)
            # HTML вместо сегмента — сессия могла истечь
            raise RuntimeError(f"не TS/фMP4: {data[:40]!r}")
        except Exception as e:
            if i == attempts - 1:
                raise
            time.sleep(2 + i * 3)


def remux(ts_path, mp4_path):
    """Склейка TS в MP4 без перекодирования."""
    for extra in (["-bsf:a", "aac_adtstoasc"], []):
        cmd = [
            str(FFMPEG), "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(ts_path), "-c", "copy", *extra,
            "-movflags", "+faststart", str(mp4_path),
        ]
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode == 0 and mp4_path.exists() and mp4_path.stat().st_size > 0:
            return True
        log(f"    ffmpeg попытка ({'aac_adtstoasc' if extra else 'чистая'}): rc={r.returncode} {r.stderr[:200]}")
    return False


def cloud_upload(local_path: Path, remote_name: str):
    """Автоматическая загрузка готового файла в облако Яндекс.Диска.
    Включается переменной окружения UPLOAD_TO_CLOUD=1, токен — YANDEX_DISK_TOKEN."""
    if os.environ.get("UPLOAD_TO_CLOUD", "0") != "1":
        return False
    token = os.environ.get("YANDEX_DISK_TOKEN", "")
    if not token:
        log("  YANDEX_DISK_TOKEN не задан — загрузка в облако пропущена")
        return False

    remote_path = f"/video/{remote_name}"
    api = ("https://cloud-api.yandex.net/v1/disk/resources/upload"
           f"?path={urllib.parse.quote(remote_path)}&overwrite=true")
    req = urllib.request.Request(api, headers={"Authorization": f"OAuth {token}", "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.loads(r.read().decode())
    except Exception as e:
        log(f"  Ошибка получения ссылки загрузки в облако: {e}")
        return False
    href = data.get("href")
    if not href:
        log(f"  Нет href для загрузки в облако: {data}")
        return False

    # потоковая PUT-загрузка, не держим весь файл в памяти
    with open(local_path, "rb") as f:
        req2 = urllib.request.Request(href, data=f, method="PUT")
        req2.add_header("Content-Type", "application/octet-stream")
        req2.add_header("User-Agent", UA)
        with urllib.request.urlopen(req2, timeout=600) as r2:
            if r2.status in (200, 201, 202):
                log(f"  В облако загружено: {remote_path}")
                return True
            log(f"  Облако вернуло status={r2.status}")
            return False


def gofile_upload(local_path: Path):
    """Загрузка файла на gofile.io (бесплатный файлообменник).
    Сначала получаем сервер через getServer, потом загружаем на него."""
    # 1. Получаем сервер загрузки
    try:
        req = urllib.request.Request("https://api.gofile.io/getServer", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.loads(r.read().decode())
    except Exception as e:
        log(f"  gofile.io getServer ошибка: {e}")
        return False

    if data.get("status") != "ok":
        log(f"  gofile.io getServer вернул ошибку: {data}")
        return False

    server = data["data"]["server"]
    upload_url = f"https://{server}/uploadFile"

    # 2. Загружаем файл на полученный сервер
    try:
        boundary = "----WebKitFormBoundary" + "".join(
            chr(c) for c in range(ord('A'), ord('Z') + 1)
        )[:16]
        body = b""
        field_name = "file"
        file_name = local_path.name
        content_type = "application/octet-stream"
        body += f"--{boundary}\r\n".encode()
        body += f'Content-Disposition: form-data; name="{field_name}"; filename="{file_name}"\r\n'.encode()
        body += f"Content-Type: {content_type}\r\n\r\n".encode()
        with open(local_path, "rb") as f:
            body += f.read()
        body += b"\r\n"
        body += f"--{boundary}--\r\n".encode()

        req2 = urllib.request.Request(
            upload_url,
            data=body,
            method="POST",
            headers={
                "User-Agent": UA,
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Content-Length": str(len(body)),
            },
        )
        with urllib.request.urlopen(req2, timeout=600) as r2:
            resp_text = r2.read().decode("utf-8", "replace")
            try:
                resp = json.loads(resp_text)
            except Exception:
                log(f"  gofile.io вернул не-JSON: {resp_text[:200]}")
                return False
            if resp.get("status") == "ok":
                dl_page = resp["data"].get("downloadPage", "")
                direct = resp["data"].get("directLink", "")
                log(f"  gofile.io загружено: {dl_page} (прямая: {direct})")
                return True
            else:
                log(f"  gofile.io ошибка загрузки: {resp}")
                return False
    except Exception as e:
        log(f"  gofile.io загрузка ошибка: {e}")
        return False


async def get_hls_session(context, item):
    """Открывает видео, дожидается плеера, возвращает URL master-плейлиста."""
    page = await context.new_page()
    m3u8_holder = []

    async def on_response(resp):
        try:
            ct = (resp.headers or {}).get("content-type", "")
            if "mpegurl" in ct and "streaming.disk.yandex.net" in resp.url:
                if not m3u8_holder:
                    m3u8_holder.append(resp.url)
        except Exception:
            pass

    page.on("response", on_response)

    file_url = f"{SHARE_URL}{urllib.parse.quote(item['path'])}"
    try:
        await page.goto(file_url, wait_until="domcontentloaded", timeout=90000)

        # устойчивое ожидание монтирования
        mounted = False
        deadline = time.monotonic() + 180
        reloaded = False
        while time.monotonic() < deadline:
            if await page.evaluate("() => !!document.querySelector('video')"):
                mounted = True
                break
            elapsed = 180 - (deadline - time.monotonic())
            if 30 < elapsed < 40 and not reloaded:
                reloaded = True
                try:
                    await page.reload(wait_until="domcontentloaded", timeout=60000)
                except Exception:
                    pass
            try:
                await page.click(f"text={item['name']}", timeout=2000)
            except Exception:
                pass
            await page.wait_for_timeout(5000)
        if not mounted:
            raise RuntimeError("плеер не смонтировался")

        # готовность стрима (появилась длительность)
        try:
            await page.wait_for_function(
                "() => { const vs=[...document.querySelectorAll('video')]; return vs.some(v=>v.duration && !isNaN(v.duration) && v.duration>0); }",
                timeout=120000,
            )
        except Exception:
            pass

        # запуск воспроизведения (создаёт HLS-сессию)
        for attempt in range(6):
            if m3u8_holder:
                break
            try:
                await page.click('[data-testid="video-player-overlay"]', timeout=3000)
            except Exception:
                try:
                    await page.mouse.click(960, 540)
                except Exception:
                    pass
            await page.wait_for_timeout(2500)

        # немного подождать перехват плейлиста
        for _ in range(10):
            if m3u8_holder:
                break
            await page.wait_for_timeout(2000)

        return m3u8_holder[0] if m3u8_holder else None
    finally:
        try:
            await page.close()
        except Exception:
            pass


async def process_item(context, item, idx, total):
    folder = item["folder"].replace(" ", "_")
    out_name = f"{folder}_{item['name']}"
    out_path = OUT_DIR / out_name
    seg_dir = SEG_ROOT / out_name.replace(".mp4", "")

    if out_path.exists() and out_path.stat().st_size > 0:
        log(f"[{idx}/{total}] {out_name} уже есть — пропуск")
        return {"name": out_name, "status": "skipped"}

    log(f"[{idx}/{total}] {out_name} ({item['size']/1024/1024:.1f} MB оригинал)")

    free = free_space_gb(BASE)
    if free < 2.0:
        log(f"  ВНИМАНИЕ: свободно на диске только {free:.1f} ГБ, риск 'no space left on device'")

    master_url = None
    for attempt in range(3):
        try:
            master_url = await get_hls_session(context, item)
            if master_url:
                break
            log(f"  попытка {attempt+1}: m3u8 не получен, повтор")
        except Exception as e:
            log(f"  попытка {attempt+1}: ошибка сессии: {e}")
        await asyncio.sleep(5)
    if not master_url:
        return {"name": out_name, "status": "failed", "error": "нет HLS-сессии"}

    master_text = fetch(master_url).decode("utf-8", "replace")
    variant_url = pick_best_variant(master_text, master_url)
    if not variant_url:
        # возможно, плейлист сразу вариантный
        if "#EXTINF" in master_text:
            variant_url = master_url
        else:
            return {"name": out_name, "status": "failed", "error": "нет вариантов в master"}

    variant_text = fetch(variant_url).decode("utf-8", "replace")
    seg_urls, total_dur = parse_variant_playlist(variant_text, variant_url)
    if not seg_urls:
        return {"name": out_name, "status": "failed", "error": "пустой плейлист"}
    log(f"  HLS: {len(seg_urls)} сегментов, длительность {total_dur:.1f}с, качество из master")

    seg_dir.mkdir(parents=True, exist_ok=True)

    def seg_path_for(i):
        return seg_dir / f"{i:05d}.ts"

    # параллельная загрузка сегментов (25 потоков), батчи по 100, с возобновлением
    todo = [(i, u) for i, u in enumerate(seg_urls)
            if not seg_path_for(i).exists() or seg_path_for(i).stat().st_size == 0]
    log(f"  HLS: {len(seg_urls)} сегментов ({len(todo)} к загрузке), длительность {total_dur:.1f}с")

    done_count = 0
    t0 = time.monotonic()

    def work(pair):
        i, surl = pair
        download_segment(surl, seg_path_for(i))
        return i

    BATCH = 100
    for batch_start in range(0, len(todo), BATCH):
        batch = todo[batch_start:batch_start + BATCH]
        with ThreadPoolExecutor(max_workers=25) as pool:
            for i in pool.map(work, batch):
                done_count += 1
                if done_count % 20 == 0 or done_count == len(todo):
                    done_size = sum(seg_path_for(k).stat().st_size for k in range(len(seg_urls))
                                    if seg_path_for(k).exists()) / 1024 / 1024
                    rate = done_count / max(1e-6, time.monotonic() - t0)
                    log(f"    {done_count}/{len(todo)} сегментов ({done_size:.0f} MB, {rate:.1f} сегм/с)")

    ts_parts = [seg_path_for(i) for i in range(len(seg_urls))]
    missing = [p for p in ts_parts if not p.exists() or p.stat().st_size == 0]
    if missing:
        return {"name": out_name, "status": "failed", "error": f"не докачано сегментов: {len(missing)}"}

    big_ts = seg_dir / "all.ts"
    with open(big_ts, "wb") as out:
        for p in ts_parts:
            out.write(p.read_bytes())

    if remux(big_ts, out_path):
        size_mb = out_path.stat().st_size / 1024 / 1024
        log(f"  ГОТОВО: {out_path.name} ({size_mb:.1f} MB, {total_dur:.1f}с)")
        shutil.rmtree(seg_dir, ignore_errors=True)
        result = {"name": out_name, "status": "ok", "mb": round(size_mb, 1), "dur": round(total_dur, 1)}
        cloud_upload(out_path, out_name)
        gofile_upload(out_path)  # дубль на бесплатный обменник gofile.io
        return result
    else:
        return {"name": out_name, "status": "failed", "error": "ffmpeg remux"}


async def main():
    start = int(sys.argv[1]) if len(sys.argv) > 1 else 0  # с какого индекса начинать (0 = первое видео)
    count = int(sys.argv[2]) if len(sys.argv) > 2 else None  # максимум видео для скачивания
    only = sys.argv[3] if len(sys.argv) > 3 else None  # формат: папка/имя, например "2 день/08.mp4"

    items = list_all_videos()
    if only:
        if "/" in only:
            target_folder, target_name = only.split("/", 1)
            items = [it for it in items
                     if it["folder"] == target_folder and it["name"] == target_name]
        else:
            items = [it for it in items if it["name"] == only or it["name"].startswith(only)]
    if start > 0:
        items = items[start:]
    if count is not None:
        items = items[:count]
    log(f"Видео к обработке: {len(items)} (начиная с индекса {start})")
    log(f"Свободно на диске: {free_space_gb(BASE):.1f} ГБ")

    results = []
    results_lock = asyncio.Lock()
    PARALLEL = 3
    sem = asyncio.Semaphore(PARALLEL)

    async def process_one(item, idx):
        async with sem:
            try:
                res = await process_item(context, item, idx, len(items))
            except Exception as e:
                res = {"name": f"{item['folder']}_{item['name']}", "status": "failed", "error": str(e)[:200]}
                log(f"  ОШИБКА: {e}")
            async with results_lock:
                results.append(res)
                with open(MANIFEST, "a", encoding="utf-8") as mf:
                    mf.write(json.dumps(res, ensure_ascii=False) + "\n")
            return res

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--autoplay-policy=no-user-gesture-required",
                "--mute-audio",
            ] + (["--no-sandbox"] if os.environ.get("CI") == "true" else []),
        )
        context = await browser.new_context(
            viewport={"width": 1920, "height": 1080},
            user_agent=UA,
            locale="ru-RU",
        )
        await context.add_init_script("Object.defineProperty(navigator,'webdriver',{get:()=>undefined});")

        tasks = [
            process_one(item, idx)
            for idx, item in enumerate(items, 1)
        ]
        await asyncio.gather(*tasks)

        await browser.close()

    ok = [r for r in results if r["status"] == "ok"]
    skipped = [r for r in results if r["status"] == "skipped"]
    failed = [r for r in results if r["status"] == "failed"]
    log("\n===== ИТОГ =====")
    log(f"ok: {len(ok)}, skipped: {len(skipped)}, failed: {len(failed)}")
    for r in failed:
        log(f"  FAILED: {r['name']}: {r.get('error')}")


if __name__ == "__main__":
    asyncio.run(main())
