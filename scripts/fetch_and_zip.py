#!/usr/bin/env python3
"""
SpotVault Full-Audio & ZIP Builder
Executa dentro do GitHub Actions para baixar as faixas completas (sem limite de 30s),
gravar tags ID3 + capa e compactar tudo em um arquivo ZIP oficial.
"""

import json
import os
import re
import sys
import time
import zipfile
from pathlib import Path

import requests
from mutagen.id3 import APIC, ID3, TALB, TIT2, TPE1, TRCK, error as ID3Error
from mutagen.mp3 import MP3
import yt_dlp


TRACKS_DIR = Path("tracks")
ARCHIVE_DIR = Path("archive")
ZIP_FILENAME = f"spotvault-quantum-capsule-f9c8edc8.zip"


def sanitize_filename(value: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]+', "", value)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:90] or "track"


def score_candidate(entry: dict, target_sec: float) -> float:
    duration = entry.get("duration")
    title = (entry.get("title") or "").lower()
    if not duration or duration <= 0:
        return 999999.0

    # Reject short previews / teasers / shorts when real song is >= 60s
    if target_sec >= 60 and (duration < 45 or duration < target_sec * 0.50):
        return 999999.0

    diff = abs(float(duration) - target_sec)
    penalty = 0.0
    for bad_word in ("shorts", "#shorts", "teaser", "preview", "snippet", "slowed", "reverb", "8d audio", "karaoke", "instrumental"):
        if bad_word in title:
            penalty += 200.0
    if "live" in title:
        penalty += 60.0
    if "official audio" in title or "topic" in (entry.get("channel") or "").lower():
        penalty -= 5.0
    return diff + penalty


def find_best_audio_url(query: str, target_sec: float) -> tuple[str | None, str]:
    search_opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "extract_flat": True,
        "ignoreerrors": True,
    }
    # 1) YouTube multi-candidate search matching real Spotify duration
    try:
        with yt_dlp.YoutubeDL(search_opts) as ydl:
            info = ydl.extract_info(f"ytsearch6:{query} official audio", download=False)
            entries = [e for e in (info or {}).get("entries", []) if e]
            if entries:
                entries.sort(key=lambda e: score_candidate(e, target_sec))
                best = entries[0]
                if score_candidate(best, target_sec) < 500000:
                    url = best.get("webpage_url") or best.get("url")
                    if url and not str(url).startswith("http"):
                        url = f"https://www.youtube.com/watch?v={url}"
                    if url:
                        return str(url), "youtube"
    except Exception as exc:
        print(f"[warn] YouTube search falhou para '{query}': {exc}")

    # 2) SoundCloud fallback
    try:
        with yt_dlp.YoutubeDL(search_opts) as ydl:
            info = ydl.extract_info(f"scsearch3:{query}", download=False)
            entries = [e for e in (info or {}).get("entries", []) if e]
            if entries:
                entries.sort(key=lambda e: score_candidate(e, target_sec))
                best = entries[0]
                url = best.get("webpage_url") or best.get("url")
                if url:
                    return str(url), "soundcloud"
    except Exception as exc:
        print(f"[warn] SoundCloud search falhou para '{query}': {exc}")

    return None, "none"


def download_cover(cover_url: str, cache: dict[str, bytes]) -> bytes | None:
    if not cover_url:
        return None
    if cover_url in cache:
        return cache[cover_url]
    try:
        resp = requests.get(cover_url, timeout=15)
        if resp.ok and len(resp.content) > 512:
            cache[cover_url] = resp.content
            return resp.content
    except Exception:
        pass
    return None


def embed_id3_tags(mp3_path: Path, track: dict, cover_bytes: bytes | None) -> float | None:
    try:
        audio = MP3(str(mp3_path))
        duration_sec = round(float(audio.info.length), 2)
    except Exception:
        duration_sec = None

    try:
        try:
            tags = ID3(str(mp3_path))
        except ID3Error:
            tags = ID3()

        tags["TIT2"] = TIT2(encoding=3, text=track["title"])
        tags["TPE1"] = TPE1(encoding=3, text=track["artist"])
        tags["TALB"] = TALB(encoding=3, text=track.get("album") or track["title"])
        tags["TRCK"] = TRCK(encoding=3, text=str(track["index"]))
        if cover_bytes:
            tags.delall("APIC")
            tags["APIC"] = APIC(
                encoding=3,
                mime="image/jpeg",
                type=3,
                desc="Cover",
                data=cover_bytes,
            )
        tags.save(str(mp3_path), v2_version=3)
    except Exception as exc:
        print(f"[warn] Falha ao gravar tags ID3 em {mp3_path.name}: {exc}")

    return duration_sec


def download_track(track: dict, cover_cache: dict[str, bytes]) -> dict:
    idx = int(track["index"])
    title = track["title"]
    artist = track["artist"]
    duration_ms = int(track.get("durationMs") or 0)
    target_sec = duration_ms / 1000.0 if duration_ms > 0 else 180.0

    safe_artist = sanitize_filename(artist.split(",")[0])
    safe_title = sanitize_filename(title)
    base_name = f"{idx:03d} - {safe_artist} - {safe_title}"
    out_template = str(TRACKS_DIR / f"{base_name}.%(ext)s")
    final_mp3 = TRACKS_DIR / f"{base_name}.mp3"

    query = f"{artist} - {title}"
    source_url, source_name = find_best_audio_url(query, target_sec)

    if not source_url:
        # Direct ytsearch fallback without flat pre-filter
        source_url = f"ytsearch1:{query} audio"
        source_name = "youtube-direct"

    ydl_opts = {
        "format": "bestaudio/best",
        "outtmpl": out_template,
        "noplaylist": True,
        "quiet": False,
        "no_warnings": True,
        "retries": 3,
        "fragment_retries": 3,
        "extractor_args": {"youtube": {"player_client": ["android", "ios", "web"]}},
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "0",
            }
        ],
    }

    last_err = ""
    for attempt in range(2):
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([source_url])
            if final_mp3.exists() and final_mp3.stat().st_size > 10000:
                cover_bytes = download_cover(track.get("coverUrl", ""), cover_cache)
                actual_sec = embed_id3_tags(final_mp3, track, cover_bytes)
                return {
                    "index": idx,
                    "title": title,
                    "artist": artist,
                    "expectedDurationMs": duration_ms,
                    "actualDurationSec": actual_sec,
                    "source": source_name,
                    "status": "downloaded",
                    "filename": final_mp3.name,
                    "sizeBytes": final_mp3.stat().st_size,
                }
        except Exception as exc:
            last_err = str(exc)
            time.sleep(2)
            # Second attempt tries SoundCloud explicitly
            if attempt == 0:
                source_url = f"scsearch1:{query}"
                source_name = "soundcloud-fallback"

    return {
        "index": idx,
        "title": title,
        "artist": artist,
        "expectedDurationMs": duration_ms,
        "actualDurationSec": None,
        "source": source_name,
        "status": "failed",
        "error": last_err or "Falha desconhecida ao baixar áudio.",
    }


def main() -> int:
    TRACKS_DIR.mkdir(parents=True, exist_ok=True)
    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)

    manifest = json.loads(Path("tracks.json").read_text(encoding="utf-8"))
    tracks = manifest.get("tracks", [])
    if not tracks:
        print("Nenhuma faixa encontrada em tracks.json")
        return 1

    cover_cache: dict[str, bytes] = {}
    results = []
    for t in tracks:
        print(f"\n>>> [{t['index']}/{len(tracks)}] Baixando faixa completa: {t['artist']} - {t['title']}")
        res = download_track(t, cover_cache)
        results.append(res)
        print(f"    Resultado: {res['status']} | fonte={res['source']} | duracao={res.get('actualDurationSec')}s")

    downloaded = [r for r in results if r["status"] == "downloaded"]
    failed = [r for r in results if r["status"] != "downloaded"]

    zip_path = ARCHIVE_DIR / ZIP_FILENAME
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for mp3_file in sorted(TRACKS_DIR.glob("*.mp3")):
            zf.write(mp3_file, arcname=f"tracks/{mp3_file.name}")
        zf.write("tracks.json", arcname="tracks.json")
        zf.write("README.md", arcname="README.md")

    # Verify ZIP integrity
    with zipfile.ZipFile(zip_path, "r") as zf:
        bad = zf.testzip()
        if bad is not None:
            raise RuntimeError(f"Arquivo ZIP corrompido em {bad}")

    report = {
        "totalTracks": len(tracks),
        "downloadedCount": len(downloaded),
        "failedCount": len(failed),
        "zipFilename": ZIP_FILENAME,
        "zipSizeBytes": zip_path.stat().st_size,
        "tracks": results,
    }
    Path("sync-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    # Also add sync-report.json inside the ZIP
    with zipfile.ZipFile(zip_path, "a", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.write("sync-report.json", arcname="sync-report.json")

    report["zipSizeBytes"] = zip_path.stat().st_size
    Path("sync-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\nConcluído: {len(downloaded)}/{len(tracks)} faixas baixadas. ZIP gerado: {zip_path} ({report['zipSizeBytes']} bytes)")
    return 0 if len(downloaded) > 0 else 1


if __name__ == "__main__":
    sys.exit(main())
