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

try:
    from playwright.async_api import async_playwright
except Exception:
    async_playwright = None

BASE = Path(__file__).parent
OUT_DIR = BASE / "videos_out"
SEG_ROOT = BASE / "segments_tmp"
FFMPEG = Path(os.environ.get("FFMPEG_PATH", "ffmpeg"))

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"

OUT_DIR.mkdir(exist_ok=True)
SEG_ROOT.mkdir(exist_ok=True)


def log(msg):
    print(msg, flush=True)


def get_disk_root_path(public_key):
    """Получает корневой путь диска (без path= API отдаёт метаданные диска)."""
    api = f"https://cloud-api.yandex.net/v1/disk/public/resources?public_key={urllib.parse.quote(public_key)}"
    req = urllib.request.Request(api, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = json.loads(r.read().decode())
    # Возвращает корневой resource диска с полем path (например "disk:/1 день")
    root_path = data.get("path")
    if not root_path:
        return "/"
    # Преобразуем "disk:/..." в публичный вид
    return root_path


def list_all_videos(public_key, share_url):
    """Рекурсивно собирает все mp4 из папок на Яндекс.Диске через публичное API."""
    items = []

    # Сначала получаем корневой путь диска (корень "/" не работает напрямую)
    try:
        root_path = get_disk_root_path(public_key)
    except Exception as e:
        log(f"Не удалось определить корневой путь диска: {e}")
        root_path = "/"

    folders = [root_path]  # начинаем с корня диска
    visited = set()

    while folders:
        folder_path = folders.pop(0)
        if folder_path in visited:
            continue
        visited.add(folder_path)

        api = (
            "https://cloud-api.yandex.net/v1/disk/public/resources"
            f"?public_key={urllib.parse.quote(public_key)}"
            f"&path={urllib.parse.quote(folder_path)}&limit=100"
        )
        req = urllib.request.Request(api, headers={"User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                data = json.loads(r.read().decode())
        except Exception as e:
            log(f"  Не удалось получить содержимое папки {folder_path}: {e}")
            continue

        for it in data.get("_embedded", {}).get("items", []):
            if it["type"] == "file" and it.get("mime_type") == "video/mp4":
                items.append({
                    "folder": os.path.dirname(folder_path) or "/",
                    "name": it["name"],
                    "path": it["path"],
                    "size": it["size"],
                })
            elif it["type"] == "dir":
                # рекурсивно заходим в подпапки
                folders.append(it["path"])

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
            raise RuntimeError(f"не TS/фMP4: {data[:40]!r}")
        except Exception as e:
            if i == attempts - 1:
                raise
            time.sleep(2 + i * 3)


def remux(ts_path, mp4_path):
    for extra in (["-bsf:a", "aac_adtstoasc"], []):
        cmd = [
            str(FFMPEG), "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(ts_path), "-c", "copy", *extra,
            "-movflags", "+faststart", str(mp4_path),
        ]
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode == 0 and mp4_path.exists() and mp4_path.stat().st_size > 0:
            return True
    return False


async def get_hls_session(context, item):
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

    file_url = f"{item['share_url']}{urllib.parse.quote(item['path'])}"
    try:
        await page.goto(file_url, wait_until="domcontentloaded", timeout=90000)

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

        try:
            await page.wait_for_function(
                "() => { const vs=[...document.querySelectorAll('video')]; return vs.some(v=>v.duration && !isNaN(v.duration) && v.duration>0); }",
                timeout=120000,
            )
        except Exception:
            pass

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
    out_name = f"{item['folder'].strip('/').replace('/', '_')}_{item['name']}"
    out_path = OUT_DIR / out_name
    seg_dir = SEG_ROOT / out_name.replace(".mp4", "")

    if out_path.exists() and out_path.stat().st_size > 0:
        log(f"[{idx}/{total}] {out_name} уже есть — пропуск")
        return {"name": out_name, "status": "skipped"}

    log(f"[{idx}/{total}] {out_name} ({item['size']/1024/1024:.1f} MB оригинал)")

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
        if "#EXTINF" in master_text:
            variant_url = master_url
        else:
            return {"name": out_name, "status": "failed", "error": "нет вариантов в master"}

    variant_text = fetch(variant_url).decode("utf-8", "replace")
    seg_urls, total_dur = parse_variant_playlist(variant_text, variant_url)
    if not seg_urls:
        return {"name": out_name, "status": "failed", "error": "пустой плейлист"}
    log(f"  HLS: {len(seg_urls)} сегментов, длительность {total_dur:.1f}с")

    seg_dir.mkdir(parents=True, exist_ok=True)

    def seg_path_for(i):
        return seg_dir / f"{i:05d}.ts"

    todo = [(i, u) for i, u in enumerate(seg_urls)
            if not seg_path_for(i).exists() or seg_path_for(i).stat().st_size == 0]
    log(f"  HLS: {len(seg_urls)} сегментов ({len(todo)} к загрузке)")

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
        return {"name": out_name, "status": "ok", "mb": round(size_mb, 1), "dur": round(total_dur, 1)}
    else:
        return {"name": out_name, "status": "failed", "error": "ffmpeg remux"}


def safe_input(prompt, default=""):
    """Безопасный input: при отсутствии stdin возвращает default."""
    try:
        val = input(prompt)
        return val.strip() if val.strip() else default
    except (EOFError, KeyboardInterrupt):
        print(f"[использую значение по умолчанию: {default}]")
        return default


async def main():
    print("=" * 60)
    print("  СКАЧИВАНИЕ ВИДЕО С ЯНДЕКС.ДИСКА")
    print("=" * 60)
    print()

    # Аргументы командной строки для неинтерактивного запуска:
    #   video_downloader.exe [share_url] [public_key] [count] [start]
    default_share = "https://disk.yandex.ru/d/beInAQoCrQaCQQ"
    default_pub = "ntAqmlpp6ioPVywDYRThPJhkGcG0mFzDQfSf50IqzbKP/46M7v04qbHCiVLmKmfTq/J6bpmRyOJonT3VoXnDag=="

    share_url = sys.argv[1] if len(sys.argv) > 1 else safe_input(f"Ссылка на диск [{default_share}]: ", default_share)
    public_key = sys.argv[2] if len(sys.argv) > 2 else safe_input(f"Публичный ключ (Enter — оставить текущий): ", default_pub)

    # Количество видео за раз
    count = None
    if len(sys.argv) > 3:
        try:
            count = int(sys.argv[3])
        except ValueError:
            count = None
    else:
        try:
            count_input = safe_input("Сколько видео скачивать за раз (Enter — все): ", "")
            count = int(count_input) if count_input else None
        except ValueError:
            count = None
            print("Неверное число, будет скачано все.")

    # С какого видео начать
    start = 0
    if len(sys.argv) > 4:
        try:
            start = int(sys.argv[4]) - 1
            if start < 0:
                start = 0
        except ValueError:
            start = 0
    else:
        try:
            start_input = safe_input("С какого номера начать (1 — с первого): ", "1")
            start = int(start_input) - 1 if start_input else 0
            if start < 0:
                start = 0
        except ValueError:
            start = 0

    print()
    print("Собираю список видео...")
    items = list_all_videos(public_key, share_url)
    print(f"Найдено видео: {len(items)}")
    for i, it in enumerate(items, 1):
        print(f"  {i}. {it['name']} ({it['size']/1024/1024:.1f} MB)")

    if start > 0:
        items = items[start:]
    if count is not None:
        items = items[:count]

    if not items:
        print("Нет видео для скачивания.")
        return

    print(f"\nБудем качать: {len(items)} видео, начиная с номера {start+1}")
    # В неинтерактивном режиме (аргументы CLI) не жмем Enter
    if len(sys.argv) <= 4:
        try:
            input("Нажмите Enter для начала...")
        except (EOFError, KeyboardInterrupt):
            pass

    results = []
    sem = asyncio.Semaphore(3)

    async def process_one(item, idx):
        async with sem:
            try:
                res = await process_item(context, item, idx, len(items))
            except Exception as e:
                res = {"name": f"{item['folder']}_{item['name']}", "status": "failed", "error": str(e)[:200]}
                log(f"  ОШИБКА: {e}")
            results.append(res)
            return res

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--autoplay-policy=no-user-gesture-required",
                "--mute-audio",
            ],
        )
        context = await browser.new_context(
            viewport={"width": 1920, "height": 1080},
            user_agent=UA,
            locale="ru-RU",
        )
        await context.add_init_script("Object.defineProperty(navigator,'webdriver',{get:()=>undefined});")

        # Добавляем share_url в каждый item для get_hls_session
        for it in items:
            it["share_url"] = share_url

        tasks = [process_one(it, i) for i, it in enumerate(items, 1)]
        await asyncio.gather(*tasks)
        await browser.close()

    ok = [r for r in results if r["status"] == "ok"]
    skipped = [r for r in results if r["status"] == "skipped"]
    failed = [r for r in results if r["status"] == "failed"]

    print("\n" + "=" * 60)
    print(f"ИТОГ: ok={len(ok)}, skipped={len(skipped)}, failed={len(failed)}")
    for r in failed:
        print(f"  ОШИБКА: {r['name']}: {r.get('error')}")
    print("=" * 60)
    print(f"Готовые файлы в папке: {OUT_DIR}")
    input("\nНажмите Enter для выхода...")


if __name__ == "__main__":
    asyncio.run(main())
