"""Telegram Bot API sendRichMessage (Bot API 10.1+) Rich Article Post Generator.

Implements native Telegram Rich Article cards:
- Single unified post containing video, slideshow gallery, collapsible details, and inline buttons.
- Video player embedded directly in the card.
- Native <tg-slideshow> carousel (swipe left/right between banner and poster).
- Native <details><summary> (tap to expand/collapse synopsis and tech specs).
- Native <h1-h6> typography hierarchy.
- Native <hr/> section dividers and <footer> channel branding.
- Full inline keyboard integration.
"""

import asyncio
import difflib
import html as html_mod
import json
import logging
import os
import re
import urllib.parse
import urllib.request
import uuid
from typing import Any, Dict, List, Optional, Tuple, Union

from .cache import extract_movie_sequel_tag
from .hashtags import generate_smart_hashtags
from .synopsis import ensure_indonesian_text

logger = logging.getLogger(__name__)


def _country_code_to_flag(code: str) -> str:
    """Convert a 2-letter ISO country code to its Unicode flag emoji."""
    if isinstance(code, str) and len(code) == 2 and code.isalpha():
        return chr(127397 + ord(code[0].upper())) + chr(127397 + ord(code[1].upper()))
    return ""


def _format_money(amount: Union[int, float]) -> str:
    """Format monetary amount to compact string (e.g., $15M, $1.2B)."""
    try:
        val = float(amount)
        if val <= 0:
            return ""
        if val >= 1_000_000_000:
            return f"${val / 1_000_000_000:.1f}B".replace(".0B", "B")
        if val >= 1_000_000:
            return f"${val / 1_000_000:.1f}M".replace(".0M", "M")
        if val >= 1_000:
            return f"${val / 1_000:.0f}K"
        return f"${val:,.0f}"
    except Exception:
        return ""


def _format_indonesian_date(date_str: str) -> str:
    """Format YYYY-MM-DD date string to Indonesian formatted date."""
    if not date_str:
        return ""
    months = [
        "Januari", "Februari", "Maret", "April", "Mei", "Juni",
        "Juli", "Agustus", "September", "Oktober", "November", "Desember"
    ]
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", str(date_str).strip())
    if m:
        year, month, day = m.group(1), int(m.group(2)), int(m.group(3))
        if 1 <= month <= 12:
            return f"{day} {months[month - 1]} {year}"
    return str(date_str).strip()


GENRE_EMOJIS = {
    "action": "💥",
    "aksi": "💥",
    "adventure": "🗺️",
    "petualangan": "🗺️",
    "animation": "🎨",
    "animasi": "🎨",
    "comedy": "🤣",
    "komedi": "🤣",
    "crime": "🕵️",
    "kriminal": "🕵️",
    "documentary": "📹",
    "dokumenter": "📹",
    "drama": "🎭",
    "family": "👨‍👩‍👧",
    "keluarga": "👨‍👩‍👧",
    "fantasy": "🧙",
    "fantasi": "🧙",
    "history": "📜",
    "sejarah": "📜",
    "horror": "😱",
    "horor": "😱",
    "music": "🎵",
    "musik": "🎵",
    "mystery": "🔍",
    "misteri": "🔍",
    "romance": "💖",
    "romantis": "💖",
    "science fiction": "🚀",
    "sci-fi": "🚀",
    "fiksi ilmiah": "🚀",
    "thriller": "🔪",
    "tv movie": "📺",
    "film tv": "📺",
    "war": "⚔️",
    "perang": "⚔️",
    "western": "🤠",
}


def _format_genre_with_emojis(genre_str: str) -> str:
    """Format genre string with matching emoji for the primary genre."""
    if not genre_str:
        return ""
    g_s = str(genre_str).strip()
    if any(ord(c) > 127 for c in g_s[:3]):
        return g_s
    first_part = g_s.split(",")[0].strip().lower()
    for k, emo in GENRE_EMOJIS.items():
        if k in first_part:
            return f"{emo} {g_s}"
    return f"🎭 {g_s}"


_VIDEO_QUALITY_RANK = {
    "2160p": 2160, "4k": 2160, "uhd": 2160,
    "1440p": 1440, "2k": 1440,
    "1080p": 1080, "full hd": 1080, "fullhd": 1080, "fhd": 1080,
    "720p": 720, "hd": 720,
    "576p": 576,
    "480p": 480, "sd": 480,
    "360p": 360,
}


def _quality_rank(label: str) -> int:
    return _VIDEO_QUALITY_RANK.get(str(label or "").strip().lower(), 0)


def _format_quality_display(label: str) -> str:
    low = str(label or "").strip().lower()
    if low == "1080p":
        return "1080p • Full HD"
    if low == "720p":
        return "720p • HD"
    if low == "2160p" or low == "4k":
        return "2160p • 4K UHD"
    return str(label or "").strip()


def _normalize_video_variants(
    video_file_id: Optional[str],
    video_variants: Optional[Union[str, List[Dict[str, Any]]]],
    primary_quality: Optional[str] = None,
) -> List[Dict[str, str]]:
    """Normalize variant input into an ordered, de-duplicated list of {quality, file_id}."""
    raw = video_variants or []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            raw = []
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list):
        raw = []

    items: List[Dict[str, str]] = []
    if video_file_id:
        items.append({
            "quality": str(primary_quality or "Video").strip(),
            "file_id": str(video_file_id).strip(),
        })

    for v in raw:
        if not isinstance(v, dict):
            continue
        fid = str(v.get("file_id") or v.get("media") or "").strip()
        if not fid:
            continue
        items.append({
            "quality": str(v.get("quality") or "").strip(),
            "file_id": fid,
        })

    seen_ids = {}
    unique: List[Dict[str, str]] = []
    for item in items:
        fid = item["file_id"]
        q = item["quality"]
        if fid in seen_ids:
            idx = seen_ids[fid]
            if unique[idx]["quality"].lower() in ("", "video", "original") and q.lower() not in ("", "video", "original"):
                unique[idx]["quality"] = q
            continue
        seen_ids[fid] = len(unique)
        unique.append(item)

    unique.sort(key=lambda item: _quality_rank(item["quality"]), reverse=True)
    return unique


def build_rich_article_payload(
    chat_id: Union[int, str],
    metadata: Dict[str, Any],
    watermark: str,
    video_file_id: Optional[str] = None,
    banner_file_id_or_url: Optional[str] = None,
    poster_file_id_or_url: Optional[str] = None,
    reply_markup: Optional[Dict[str, Any]] = None,
    protect_content: bool = False,
    disable_notification: bool = False,
    video_variants: Optional[Union[str, List[Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    """Build the complete JSON payload for Telegram Bot API `sendRichMessage`.

    Returns a dict ready to be JSON-encoded and sent to /sendRichMessage.
    """
    title = (metadata.get("title") or "Film").strip()
    year = metadata.get("year")
    season = metadata.get("season")
    episode = metadata.get("episode")
    rating = metadata.get("rating")
    genre = metadata.get("genre")
    resolution = metadata.get("resolution")
    duration = metadata.get("duration")
    file_size = metadata.get("fileSize")
    audio = metadata.get("audio") or metadata.get("audioCodec")
    subtitle = metadata.get("subtitle")
    director = metadata.get("director")
    actors = metadata.get("actors")
    synopsis = (metadata.get("synopsis") or "").strip()
    if synopsis:
        synopsis = ensure_indonesian_text(synopsis)
    source = metadata.get("source")
    video_codec = metadata.get("videoCodec")
    audio_codec = metadata.get("audioCodec")
    audio_channels = metadata.get("audioChannels")
    release_group = metadata.get("releaseGroup")

    tagline = (metadata.get("tagline") or "").strip()
    original_title = (metadata.get("original_title") or "").strip()
    prod_countries = (metadata.get("production_countries") or "").strip()
    country_codes = metadata.get("country_codes") or []
    spoken_langs = (metadata.get("spoken_languages") or "").strip()
    runtime_min = metadata.get("runtime_minutes")
    budget = metadata.get("budget") or 0
    revenue = metadata.get("revenue") or 0
    popularity = metadata.get("popularity") or 0.0
    release_date = (metadata.get("release_date") or "").strip()
    certification = (metadata.get("certification") or "").strip()
    writer = (metadata.get("writer") or "").strip()
    studio = (metadata.get("studio") or "").strip()
    awards = (metadata.get("awards") or "").strip()
    rotten_tomatoes = (metadata.get("rotten_tomatoes") or "").strip()
    metascore = (metadata.get("metascore") or "").strip()
    watch_providers = metadata.get("watch_providers") or []
    gallery_images = metadata.get("gallery_images") or []

    clean_wm = (watermark or "").lstrip("@").strip()
    channel_display = f"@{clean_wm}" if clean_wm else "@filmindochannel"

    # Title display
    title_disp = html_mod.escape(title.upper())
    if season is not None and episode is not None:
        title_disp += f" (S{int(season):02d}E{int(episode):02d})"
    elif year:
        title_disp += f" ({year})"

    html_parts: List[str] = []
    media_items: List[Dict[str, Any]] = []

    # 1. VIDEO (Film Player at top of card)
    video_items = _normalize_video_variants(video_file_id, video_variants, resolution)
    if len(video_items) == 1:
        html_parts.append('<video src="tg://video?id=film_video"></video>')
        media_items.append({
            "id": "film_video",
            "media": {
                "type": "video",
                "media": video_items[0]["file_id"]
            }
        })
    elif len(video_items) > 1:
        variant_labels = list(dict.fromkeys(v["quality"] for v in video_items if v.get("quality")))
        if variant_labels:
            html_parts.append(
                f"<p>🎞️ <b>Kualitas Tersedia:</b> {html_mod.escape(' • '.join(variant_labels))} "
                f"<i>(geser video untuk pilih kualitas)</i></p>"
            )
        video_tags: List[str] = []
        for idx, item in enumerate(video_items):
            vid_id = "film_video" if idx == 0 else f"film_video_{idx + 1}"
            video_tags.append(f'<video src="tg://video?id={vid_id}"/>')
            media_items.append({
                "id": vid_id,
                "media": {
                    "type": "video",
                    "media": item["file_id"]
                }
            })
        html_parts.append(f"<tg-slideshow>\n{''.join(video_tags)}\n</tg-slideshow>")

    # 2. HEADING (Film Title & Tagline)
    html_parts.append(f"<h1>🎬 {title_disp}</h1>")
    if tagline:
        html_parts.append(f"<p>✨ <i>&ldquo;{html_mod.escape(tagline)}&rdquo;</i></p>")

    # 3. SLIDESHOW (Banner, Poster & Stills swipeable gallery — max 3 distinct images)
    slideshow_imgs: List[str] = []
    all_gallery: List[str] = []
    if banner_file_id_or_url:
        all_gallery.append(banner_file_id_or_url)
    if poster_file_id_or_url and poster_file_id_or_url not in all_gallery:
        all_gallery.append(poster_file_id_or_url)

    known_primary = set()
    if banner_file_id_or_url:
        known_primary.add(banner_file_id_or_url)
        if metadata.get("backdrop_url"):
            known_primary.add(metadata.get("backdrop_url"))
    if poster_file_id_or_url:
        known_primary.add(poster_file_id_or_url)
        if metadata.get("poster_url"):
            known_primary.add(metadata.get("poster_url"))

    # Gambar ke-3: Cuplikan adegan film langsung dari API TMDB
    tmdb_still = metadata.get("still_url")
    if tmdb_still and tmdb_still not in all_gallery and tmdb_still not in known_primary and len(all_gallery) < 3:
        all_gallery.append(tmdb_still)
    else:
        for g_url in gallery_images:
            if g_url and g_url not in all_gallery and g_url not in known_primary and len(all_gallery) < 3:
                all_gallery.append(g_url)

    for idx, img_src in enumerate(all_gallery):
        img_id = "banner_img" if idx == 0 else ("poster_img" if idx == 1 else f"gallery_img_{idx + 1}")
        slideshow_imgs.append(f'<img src="tg://photo?id={img_id}"/>')
        media_items.append({
            "id": img_id,
            "media": {
                "type": "photo",
                "media": img_src
            }
        })

    if slideshow_imgs:
        if len(slideshow_imgs) > 1:
            imgs_content = f"<tg-slideshow>\n{''.join(slideshow_imgs)}\n</tg-slideshow>"
            summary_label = f"🖼️ Poster &amp; Banner HD ({len(slideshow_imgs)} gambar)"
        else:
            imgs_content = slideshow_imgs[0]
            summary_label = "🖼️ Poster &amp; Banner HD"
        html_parts.append(
            f"<details>\n"
            f"<summary>{summary_label}</summary>\n"
            f"{imgs_content}\n"
            f"</details>"
        )

    # Fallback retrieve rating/genre/extra fields if missing from cache
    if title:
        try:
            from .cache import MetadataCache
            _c = MetadataCache()
            clean_t = re.sub(r"[^\w\s]", "", title).strip()
            c_key = f"rating_v2_{clean_t.lower()}_{year}" if year else f"rating_v2_{clean_t.lower()}"
            cached_raw = _c.get_setting(c_key, "")
            if cached_raw:
                c_data = json.loads(cached_raw)
                if not rating and c_data.get("rating"):
                    rating = c_data["rating"]
                if not genre and c_data.get("genre"):
                    genre = c_data["genre"]
                if not director and c_data.get("director"):
                    director = c_data["director"]
                if not actors and c_data.get("actors"):
                    actors = c_data["actors"]
                if not tagline and c_data.get("tagline"):
                    tagline = c_data["tagline"]
                if not original_title and c_data.get("original_title"):
                    original_title = c_data["original_title"]
                if not prod_countries and c_data.get("production_countries"):
                    prod_countries = c_data["production_countries"]
                if not country_codes and c_data.get("country_codes"):
                    country_codes = c_data["country_codes"]
                if not spoken_langs and c_data.get("spoken_languages"):
                    spoken_langs = c_data["spoken_languages"]
                if not runtime_min and c_data.get("runtime_minutes"):
                    runtime_min = c_data["runtime_minutes"]
                if not budget and c_data.get("budget"):
                    budget = c_data["budget"]
                if not revenue and c_data.get("revenue"):
                    revenue = c_data["revenue"]
                if not popularity and c_data.get("popularity"):
                    popularity = c_data["popularity"]
                if not release_date and c_data.get("release_date"):
                    release_date = c_data["release_date"]
                if not certification and c_data.get("certification"):
                    certification = c_data["certification"]
                if not writer and c_data.get("writer"):
                    writer = c_data["writer"]
                if not studio and c_data.get("studio"):
                    studio = c_data["studio"]
                if not awards and c_data.get("awards"):
                    awards = c_data["awards"]
                if not rotten_tomatoes and c_data.get("rotten_tomatoes"):
                    rotten_tomatoes = c_data["rotten_tomatoes"]
                if not metascore and c_data.get("metascore"):
                    metascore = c_data["metascore"]
                if not watch_providers and c_data.get("watch_providers"):
                    watch_providers = c_data["watch_providers"]
        except Exception:
            pass

    # 4. BADGES (Rating Bar & Genre, plus Country flags, Runtime, Content Rating)
    badge_items: List[str] = []

    clean_rating = None
    if rating:
        m = re.search(r"(\d+(?:\.\d+)?)", str(rating))
        if m:
            clean_rating = f"{m.group(1)}/10"
        elif str(rating).strip().lower() not in ("none", "n/a", "-", "", "0", "0.0"):
            clean_rating = str(rating).strip()

    if clean_rating:
        m_s = re.search(r"(\d+(?:\.\d+)?)", clean_rating)
        bar_str = ""
        if m_s:
            try:
                score = float(m_s.group(1))
                filled = max(0, min(10, int(round(score))))
                bar_str = " " + ("█" * filled + "░" * (10 - filled))
            except ValueError:
                pass
        badge_items.append(f"⭐ <b>{html_mod.escape(clean_rating)}</b>{bar_str}")
    else:
        badge_items.append("⭐ <b>Belum ada</b>")

    if genre:
        badge_items.append(html_mod.escape(_format_genre_with_emojis(str(genre))))

    if country_codes and isinstance(country_codes, list):
        flags = "".join([_country_code_to_flag(c) for c in country_codes[:2] if _country_code_to_flag(c)])
        if flags:
            badge_items.append(flags)

    if runtime_min and isinstance(runtime_min, (int, float)) and runtime_min > 0:
        h = int(runtime_min) // 60
        m = int(runtime_min) % 60
        rt_str = f"{h}j {m}m" if h else f"{m}m"
        badge_items.append(f"⏱️ {rt_str}")

    if certification:
        cert_icon = "🔞" if any(x in certification.upper() for x in ["17", "18", "21", "R", "NC-17", "DEWASA"]) else "🏷️"
        badge_items.append(f"{cert_icon} {html_mod.escape(certification)}")

    if badge_items:
        html_parts.append(f"<p>{' • '.join(badge_items)}</p>")

    # Status Badges: Trending, Baru Rilis, Rating Tinggi
    status_badges: List[str] = []
    if release_date:
        try:
            import datetime
            rel_dt = datetime.datetime.strptime(str(release_date)[:10], "%Y-%m-%d").date()
            diff_days = (datetime.date.today() - rel_dt).days
            if 0 <= diff_days <= 45:
                status_badges.append("🆕 <b>BARU RILIS</b>")
            elif diff_days < 0:
                status_badges.append("🔜 <b>SEGERA TAYANG</b>")
        except Exception:
            pass

    try:
        if float(popularity) >= 50.0:
            status_badges.append("🔥 <b>SEDANG TRENDING</b>")
    except (ValueError, TypeError):
        pass

    if clean_rating:
        m_s = re.search(r"(\d+(?:\.\d+)?)", clean_rating)
        if m_s:
            try:
                if float(m_s.group(1)) >= 8.0 and "🔥 <b>SEDANG TRENDING</b>" not in status_badges:
                    status_badges.append("🏆 <b>RATING TINGGI</b>")
            except ValueError:
                pass

    if status_badges:
        html_parts.append(f"<p>{' • '.join(status_badges)}</p>")

    html_parts.append("<hr/>")

    # 5. EXPANDABLE DETAILS — Sinopsis Lengkap (hanya di dalam lipatan agar tidak double)
    if synopsis:
        clean_synopsis = html_mod.escape(synopsis)
        html_parts.append(
            f"<details>\n"
            f"<summary>📖 Sinopsis Lengkap</summary>\n"
            f"{clean_synopsis}\n"
            f"</details>"
        )

    # 6. EXPANDABLE DETAILS — Spesifikasi & Pemain Lengkap
    spec_lines: List[str] = ["📌 <b>Informasi Film:</b>"]
    if year:
        spec_lines.append(f"🗓️ <b>Tahun :</b> {html_mod.escape(str(year))}")
    if original_title and original_title.lower() != title.lower():
        spec_lines.append(f"🏷️ <b>Judul Asli :</b> {html_mod.escape(original_title)}")
    if release_date:
        formatted_date = _format_indonesian_date(release_date)
        if formatted_date:
            spec_lines.append(f"📅 <b>Rilis :</b> {html_mod.escape(formatted_date)}")
    if genre:
        spec_lines.append(f"🎭 <b>Genre :</b> {html_mod.escape(str(genre))}")
    if director:
        spec_lines.append(f"🎬 <b>Sutradara :</b> {html_mod.escape(str(director))}")
    if writer:
        spec_lines.append(f"✍️ <b>Penulis :</b> {html_mod.escape(writer)}")
    if actors:
        spec_lines.append(f"👥 <b>Pemeran :</b> {html_mod.escape(str(actors))}")
    if prod_countries:
        country_display = prod_countries
        if country_codes and isinstance(country_codes, list):
            flags = " ".join([_country_code_to_flag(c) for c in country_codes[:2] if _country_code_to_flag(c)])
            if flags:
                country_display = f"{flags} {country_display}"
        spec_lines.append(f"🌍 <b>Negara :</b> {html_mod.escape(country_display)}")
    if spoken_langs:
        spec_lines.append(f"🗣️ <b>Bahasa :</b> {html_mod.escape(spoken_langs)}")
    if studio:
        spec_lines.append(f"🏢 <b>Studio :</b> {html_mod.escape(studio)}")
    if certification:
        spec_lines.append(f"🔞 <b>Rating Usia :</b> {html_mod.escape(certification)}")
    if budget and isinstance(budget, (int, float)) and budget > 0:
        spec_lines.append(f"💰 <b>Budget :</b> {html_mod.escape(_format_money(budget))}")
    if revenue and isinstance(revenue, (int, float)) and revenue > 0:
        spec_lines.append(f"💵 <b>Box Office :</b> {html_mod.escape(_format_money(revenue))}")
    if resolution:
        if len(video_items) > 1:
            res_display = ", ".join(dict.fromkeys(_format_quality_display(v["quality"]) for v in video_items if v.get("quality")))
        else:
            res_display = str(resolution)
            if resolution == "1080p":
                res_display = "1080p • Full HD"
            elif resolution == "720p":
                res_display = "720p • HD"
            elif resolution == "2160p":
                res_display = "2160p • 4K UHD"
        spec_lines.append(f"🎞️ <b>Kualitas :</b> {html_mod.escape(res_display)}")
    if source:
        spec_lines.append(f"📡 <b>Source :</b> {html_mod.escape(str(source))}")
    if video_codec:
        spec_lines.append(f"💿 <b>Video :</b> {html_mod.escape(str(video_codec))}")
    if release_group:
        spec_lines.append(f"🏷️ <b>Release :</b> {html_mod.escape(str(release_group))}")
    if file_size:
        spec_lines.append(f"📦 <b>Ukuran :</b> {html_mod.escape(str(file_size))}")
    if duration:
        spec_lines.append(f"⏱️ <b>Durasi :</b> {html_mod.escape(str(duration))}")
    elif runtime_min and isinstance(runtime_min, (int, float)) and runtime_min > 0:
        h = int(runtime_min) // 60
        m = int(runtime_min) % 60
        rt_full = f"{h}j {m}m ({int(runtime_min)} menit)" if h else f"{int(runtime_min)} menit"
        spec_lines.append(f"⏱️ <b>Durasi :</b> {html_mod.escape(rt_full)}")
    if audio:
        spec_lines.append(f"🔊 <b>Audio :</b> {html_mod.escape(str(audio))}")
    elif audio_codec:
        ac_str = f"{audio_codec} {audio_channels}" if audio_channels else audio_codec
        spec_lines.append(f"🔊 <b>Audio :</b> {html_mod.escape(str(ac_str))}")
    if subtitle:
        spec_lines.append(f"💬 <b>Subtitle :</b> {html_mod.escape(str(subtitle))}")

    if len(spec_lines) > 1:
        specs_body = "<br/>\n".join(spec_lines)
        html_parts.append(
            f"<details>\n"
            f"<summary>ℹ️ Detail Spesifikasi &amp; Pemain</summary>\n"
            f"{specs_body}\n"
            f"</details>"
        )

    # 7. EXPANDABLE DETAILS — Penghargaan & Rating Lain (Awards, Rotten Tomatoes, Metascore)
    awards_lines: List[str] = []
    if rotten_tomatoes:
        awards_lines.append(f"🍅 <b>Rotten Tomatoes :</b> {html_mod.escape(str(rotten_tomatoes))}")
    if metascore:
        awards_lines.append(f"📊 <b>Metascore :</b> {html_mod.escape(str(metascore))}")
    if awards:
        awards_lines.append(f"🏅 <b>Penghargaan :</b> {html_mod.escape(str(awards))}")

    if awards_lines:
        awards_body = "<br/>\n".join(awards_lines)
        html_parts.append(
            f"<details>\n"
            f"<summary>🏆 Penghargaan &amp; Rating Lain</summary>\n"
            f"{awards_body}\n"
            f"</details>"
        )

    # 8. EXPANDABLE DETAILS — Tersedia di Platform (Streaming Providers)
    if watch_providers:
        platform_icons = {
            "netflix": "🟥",
            "disney": "🟦",
            "hotstar": "🟦",
            "vidio": "🟩",
            "prime": "🟨",
            "amazon": "🟨",
            "apple": "⬛",
            "hbo": "🟪",
            "max": "🟪",
            "viu": "🟨",
            "wetv": "🟧",
            "catchplay": "🟧",
            "iqiyi": "🟩",
        }
        wp_lines: List[str] = []
        for wp in watch_providers:
            wp_name = wp.strip() if isinstance(wp, str) else (wp.get("provider_name") or wp.get("name") or "").strip()
            if not wp_name:
                continue
            icon = "▶️"
            clean_wp = wp_name.lower()
            for k, ico in platform_icons.items():
                if k in clean_wp:
                    icon = ico
                    break
            wp_lines.append(f"• <b>{html_mod.escape(wp_name)}</b> {icon}")

        if wp_lines:
            wp_body = "<br/>\n".join(wp_lines)
            html_parts.append(
                f"<details>\n"
                f"<summary>📺 Tersedia di Platform</summary>\n"
                f"{wp_body}\n"
                f"</details>"
            )

    # 7. EXPANDABLE DETAILS — Tonton Juga Film Lain (Rekomendasi Pintar Katalog Channel)
    if clean_wm and genre:
        try:
            from .cache import MetadataCache
            _mc = MetadataCache()
            similar_movies = _mc.get_similar_movies(clean_wm, genre=genre, exclude_title=title, limit=3)
            if similar_movies:
                sim_links = []
                for sm in similar_movies:
                    sm_title = html_mod.escape(sm.get("title") or "Film")
                    sm_year = f" ({sm['year']})" if sm.get("year") else ""
                    sm_mid = sm.get("message_id")
                    sm_genre = f" — <i>{html_mod.escape(sm['genre'])}</i>" if sm.get("genre") else ""
                    sim_links.append(f'• <a href="https://t.me/{clean_wm}/{sm_mid}">🎬 <b>{sm_title}{sm_year}</b>{sm_genre}</a>')

                sim_body = "<br/>\n".join(sim_links)
                html_parts.append(
                    f"<details>\n"
                    f"<summary>🍿 Tonton Juga Film Lain</summary>\n"
                    f"{sim_body}\n"
                    f"</details>"
                )
        except Exception as se:
            logger.debug(f"Failed to fetch similar movies: {se}")

    # 8. EXPANDABLE DETAILS — Urutan Nonton (Franchise / Universe Collection)
    collection = metadata.get("collection")
    if not collection and title:
        try:
            from .cache import MetadataCache
            _c = MetadataCache()
            clean_t = re.sub(r"[^\w\s]", "", title).strip()
            c_key = f"rating_v2_{clean_t.lower()}_{year}" if year else f"rating_v2_{clean_t.lower()}"
            cached_raw = _c.get_setting(c_key, "")
            if cached_raw:
                c_data = json.loads(cached_raw)
                if c_data.get("collection"):
                    collection = c_data["collection"]
        except Exception:
            pass

    if collection and isinstance(collection, dict) and len(collection.get("parts", [])) > 1:
        parts = collection.get("parts", [])
        col_name = collection.get("name") or "Universe"
        from .cache import MetadataCache
        _mc = MetadataCache()

        number_emojis = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣", "🔟"]
        part_lines = []
        for idx, part in enumerate(parts):
            num = number_emojis[idx] if idx < len(number_emojis) else f"{idx + 1}."
            p_title = (part.get("title") or "Film").strip()
            p_year = part.get("year")
            p_year_str = f" ({p_year})" if p_year else ""

            # Check if this part is the current movie being posted
            p_norm = re.sub(r"[^\w\s]", "", p_title).lower().strip()
            t_norm = re.sub(r"[^\w\s]", "", title).lower().strip()
            s_p = extract_movie_sequel_tag(p_title)
            s_t = extract_movie_sequel_tag(title)
            p_words = p_norm.split()
            t_words = t_norm.split()
            is_current = (s_p == s_t) and (
                p_norm == t_norm
                or p_norm.replace("q", "k") == t_norm.replace("q", "k")
                or (len(p_words) == len(t_words) and bool(year and p_year and abs(year - p_year) <= 1) and difflib.SequenceMatcher(None, p_norm, t_norm).ratio() >= 0.90)
            )

            if is_current:
                part_lines.append(f"{num} <b>{html_mod.escape(p_title)}{p_year_str}</b> 📍 <i>(Film Ini)</i>")
            else:
                existing = _mc.find_existing_movie(p_title, p_year, clean_wm) if clean_wm else None
                if existing and existing.get("message_id"):
                    mid = existing["message_id"]
                    part_lines.append(f'{num} <a href="https://t.me/{clean_wm}/{mid}">{html_mod.escape(p_title)}{p_year_str}</a>')
                else:
                    part_lines.append(f"{num} {html_mod.escape(p_title)}{p_year_str}")

        if part_lines:
            col_body = "<br/>\n".join(part_lines)
            html_parts.append(
                f"<details>\n"
                f"<summary>🗺️ Urutan Nonton: {html_mod.escape(col_name)}</summary>\n"
                f"{col_body}\n"
                f"</details>"
            )

    # 9. SMART HASHTAGS
    hashtags = generate_smart_hashtags(title=title, year=year, genre=genre, actors=actors)
    if hashtags:
        html_parts.append(f"<p>{html_mod.escape(hashtags)}</p>")

    html_parts.append("<hr/>")

    # 10. FOOTER
    html_parts.append(f"<footer>🍿 Channel Resmi: {channel_display}</footer>")

    # Compile rich_message object
    rich_msg_obj: Dict[str, Any] = {
        "html": "\n".join(html_parts)
    }
    if media_items:
        rich_msg_obj["media"] = media_items

    payload: Dict[str, Any] = {
        "chat_id": chat_id,
        "rich_message": rich_msg_obj,
    }

    if reply_markup:
        payload["reply_markup"] = reply_markup
    if protect_content:
        payload["protect_content"] = True
    if disable_notification:
        payload["disable_notification"] = True

    return payload


_LAST_RICH_POST_ERROR: str = ""


def get_last_rich_post_error() -> str:
    """Return the last error string recorded by async_send_rich_article_post."""
    return _LAST_RICH_POST_ERROR


def _download_photo_bytes(
    url: str,
    timeout: int = 10,
    max_bytes: int = 10 * 1024 * 1024,
) -> Optional[Tuple[bytes, str, str]]:
    """Download an external HTTP(S) photo URL into validated (bytes, content_type, ext).

    Returns None on network error, non-image payload, or size > 10MB (Telegram photo limit).
    """
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read(max_bytes + 1)
        if not data or len(data) > max_bytes:
            return None
        if data[:3] == b"\xff\xd8\xff":
            return data, "image/jpeg", "jpg"
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            return data, "image/png", "png"
        # Convert WebP/other valid image formats to JPEG via Pillow; reject HTML/corrupt data
        from io import BytesIO
        from PIL import Image

        with Image.open(BytesIO(data)) as im:
            rgb = im.convert("RGB")
            buf = BytesIO()
            rgb.save(buf, format="JPEG", quality=90)
            out = buf.getvalue()
            if out and len(out) <= max_bytes:
                return out, "image/jpeg", "jpg"
        return None
    except Exception as e:
        logger.debug(f"Failed to download rich post photo {url}: {e}")
        return None


async def async_send_rich_article_post(
    bot_token: str,
    chat_id: Union[int, str],
    metadata: Dict[str, Any],
    watermark: str,
    video_file_id: Optional[str] = None,
    banner_file_id_or_url: Optional[str] = None,
    poster_file_id_or_url: Optional[str] = None,
    banner_path: Optional[str] = None,
    poster_path: Optional[str] = None,
    reply_markup: Optional[Dict[str, Any]] = None,
    protect_content: bool = False,
    disable_notification: bool = False,
    video_variants: Optional[Union[str, List[Dict[str, Any]]]] = None,
) -> Optional[Dict[str, Any]]:
    """Send rich article post using Telegram Bot API sendRichMessage.

    Supports local file attachments via multipart/form-data with attach://.
    External HTTP(S) photo URLs (such as TMDb still/gallery images) are downloaded
    locally and uploaded via attach:// so Telegram never fails with
    "Bad Request: failed to get HTTP URL content".
    Returns the message result dict from Telegram on success, or None on error.
    """
    url = f"https://api.telegram.org/bot{bot_token}/sendRichMessage"

    # attach_name -> (filename, content_type, raw_bytes)
    files_to_upload: Dict[str, Tuple[str, str, bytes]] = {}

    def _load_local_file(attach_name: str, path: Optional[str]) -> Optional[str]:
        if path and os.path.exists(path) and os.path.getsize(path) > 0:
            try:
                with open(path, "rb") as f:
                    raw = f.read()
                if raw:
                    ctype = "image/png" if raw[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg"
                    files_to_upload[attach_name] = (os.path.basename(path), ctype, raw)
                    return f"attach://{attach_name}"
            except Exception as fe:
                logger.debug(f"Failed to read local file {path}: {fe}")
        return None

    local_banner = _load_local_file("banner_file", banner_path)
    if local_banner:
        banner_file_id_or_url = local_banner

    local_poster = _load_local_file("poster_file", poster_path)
    if local_poster:
        poster_file_id_or_url = local_poster

    def _is_http_url(val: Any) -> bool:
        return isinstance(val, str) and val.startswith(("http://", "https://"))

    global _LAST_RICH_POST_ERROR
    _LAST_RICH_POST_ERROR = ""

    def _build_filtered_payload(
        drop_urls: set,
        allowed_http_urls: Optional[set] = None,
        include_banner: bool = True,
        include_poster: bool = True,
        include_variants: bool = True,
    ) -> Dict[str, Any]:
        def _keep(u: Any) -> bool:
            if not u:
                return False
            if u in drop_urls:
                return False
            if allowed_http_urls is not None and _is_http_url(u) and u not in allowed_http_urls:
                return False
            return True

        b_src = banner_file_id_or_url if (include_banner and _keep(banner_file_id_or_url)) else None
        p_src = poster_file_id_or_url if (include_poster and _keep(poster_file_id_or_url)) else None
        meta_copy = metadata
        if (drop_urls or allowed_http_urls is not None) and isinstance(metadata, dict):
            meta_copy = dict(metadata)
            if not _keep(meta_copy.get("still_url")):
                meta_copy["still_url"] = None
            if meta_copy.get("gallery_images"):
                meta_copy["gallery_images"] = [
                    u for u in meta_copy["gallery_images"] if _keep(u)
                ]
        p = build_rich_article_payload(
            chat_id=chat_id,
            metadata=meta_copy,
            watermark=watermark,
            video_file_id=video_file_id,
            banner_file_id_or_url=b_src,
            poster_file_id_or_url=p_src,
            reply_markup=reply_markup,
            protect_content=protect_content,
            disable_notification=disable_notification,
            video_variants=video_variants if include_variants else None,
        )
        return p

    payload = _build_filtered_payload(set())

    # Unduh semua URL foto HTTP(S) di media_items secara lokal lalu unggah via attach://
    # agar Telegram tidak pernah gagal dengan "Bad Request: failed to get HTTP URL content".
    http_photo_urls: List[str] = []
    for item in payload.get("rich_message", {}).get("media") or []:
        m = item.get("media") or {}
        target = m.get("media")
        if m.get("type") == "photo" and _is_http_url(target) and target not in http_photo_urls:
            http_photo_urls.append(target)

    url_to_attach: Dict[str, str] = {}
    failed_urls: set = set()
    if http_photo_urls:
        dl_results = await asyncio.gather(
            *(asyncio.to_thread(_download_photo_bytes, u) for u in http_photo_urls)
        )
        for idx, (u, dl) in enumerate(zip(http_photo_urls, dl_results)):
            if dl:
                raw_bytes, ctype, ext = dl
                aname = f"remote_img_{idx + 1}"
                files_to_upload[aname] = (f"{aname}.{ext}", ctype, raw_bytes)
                url_to_attach[u] = f"attach://{aname}"
            else:
                logger.warning(f"sendRichMessage: gagal unduh foto eksternal {u}; dilewati agar Rich Post tetap terkirim.")
                failed_urls.add(u)

    def _apply_attaches(p: Dict[str, Any]) -> Dict[str, Any]:
        if url_to_attach:
            for item in p.get("rich_message", {}).get("media") or []:
                m = item.get("media") or {}
                target = m.get("media")
                if m.get("type") == "photo" and target in url_to_attach:
                    m["media"] = url_to_attach[target]
        return p

    if failed_urls:
        # Rebuild tanpa URL yang gagal dan jangan tarik URL HTTP baru yang belum diunduh
        payload = _build_filtered_payload(failed_urls, allowed_http_urls=set(url_to_attach.keys()))

    payload = _apply_attaches(payload)

    def _active_attachments(p: Dict[str, Any]) -> Dict[str, Tuple[str, str, bytes]]:
        referenced = set()
        for item in p.get("rich_message", {}).get("media") or []:
            target = (item.get("media") or {}).get("media")
            if isinstance(target, str) and target.startswith("attach://"):
                referenced.add(target[len("attach://"):])
        return {k: v for k, v in files_to_upload.items() if k in referenced}

    def _sync_request(p: Dict[str, Any]):
        active_files = _active_attachments(p)
        if not active_files:
            data = json.dumps(p).encode("utf-8")
            req = urllib.request.Request(
                url,
                data=data,
                headers={"Content-Type": "application/json"},
            )
        else:
            boundary = f"----WebKitFormBoundary{uuid.uuid4().hex}"
            body = bytearray()
            for k, v in p.items():
                body.extend(f"--{boundary}\r\n".encode())
                body.extend(f'Content-Disposition: form-data; name="{k}"\r\n\r\n'.encode())
                body.extend(json.dumps(v).encode() if isinstance(v, (dict, list)) else str(v).encode())
                body.extend(b"\r\n")
            for fname, (filename, ctype, raw_bytes) in active_files.items():
                body.extend(f"--{boundary}\r\n".encode())
                body.extend(f'Content-Disposition: form-data; name="{fname}"; filename="{filename}"\r\n'.encode())
                body.extend(f"Content-Type: {ctype}\r\n\r\n".encode())
                body.extend(raw_bytes)
                body.extend(b"\r\n")
            body.extend(f"--{boundary}--\r\n".encode())
            req = urllib.request.Request(
                url,
                data=bytes(body),
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            )

        with urllib.request.urlopen(req, timeout=120) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _is_timeout_error(exc: Exception) -> bool:
        if isinstance(exc, TimeoutError):
            return True
        reason = getattr(exc, "reason", None)
        if isinstance(reason, TimeoutError):
            return True
        return "timed out" in str(exc).lower()

    def _is_transient_http(code: int, body_err: str) -> Optional[float]:
        if code == 429:
            try:
                parsed = json.loads(body_err)
                ra = parsed.get("parameters", {}).get("retry_after")
                if ra is not None:
                    return min(max(float(ra), 1.0), 10.0)
            except Exception:
                pass
            return 2.0
        if code in (500, 502, 503, 504):
            return 1.5
        return None

    async def _attempt_send(p: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], Optional[str], Optional[int]]:
        max_transient_tries = 2
        for attempt in range(max_transient_tries):
            try:
                res = await asyncio.to_thread(_sync_request, p)
                if res and res.get("ok"):
                    logger.info(f"sendRichMessage successful: msg_id={res['result'].get('message_id')}")
                    return res.get("result"), None, 200
                err_desc = str(res.get("description") if isinstance(res, dict) else res)
                err_code = res.get("error_code") if isinstance(res, dict) else None
                logger.warning(f"sendRichMessage returned error: {res}")
                return None, err_desc, err_code
            except urllib.error.HTTPError as he:
                body_err = he.read().decode("utf-8", errors="ignore")
                logger.warning(f"sendRichMessage HTTP {he.code}: {body_err}")
                wait_sec = _is_transient_http(he.code, body_err)
                if wait_sec is not None and attempt + 1 < max_transient_tries:
                    await asyncio.sleep(wait_sec)
                    continue
                return None, body_err, he.code
            except Exception as e:
                logger.warning(f"sendRichMessage failed: {e}")
                if _is_timeout_error(e):
                    # Read timeout terjadi SETELAH request dikirim ke Telegram; server Telegram
                    # kemungkinan besar tetap menerbitkan Rich Post. Jangan return None agar
                    # caller tidak jatuh ke fallback legacy (mencegah postingan double).
                    return {"_timed_out": True, "_error": str(e)}, str(e), None
                # Retry 1x pada transient network/SSL reset sebelum menyerah
                if attempt + 1 < max_transient_tries:
                    await asyncio.sleep(1.5)
                    continue
                return None, str(e), None
        return None, "Max retries exceeded", None

    res_msg, err_msg, err_code = await _attempt_send(payload)
    if res_msg:
        return res_msg

    _LAST_RICH_POST_ERROR = f"HTTP {err_code}: {err_msg}" if err_code else str(err_msg or "")

    # Fatal permission / chat errors cannot be fixed by simplifying Rich Post media
    err_low = str(err_msg or "").lower()
    fatal_perm = any(
        tok in err_low
        for tok in ("chat not found", "bot was kicked", "not enough rights", "have no rights", "chat_write_forbidden", "unauthorized")
    )
    if fatal_perm:
        return None

    seen_sigs = {json.dumps(payload, sort_keys=True)}
    candidates: List[Tuple[str, Dict[str, Any], bool]] = []

    # 1. URL HTTP error: drop semua URL HTTP eksternal (tetap pertahankan file lokal)
    if any(tok in err_low for tok in ("failed to get http url content", "wrong type of the web page content", "webpage_curl_failed")):
        candidates.append((
            "without external HTTP photo URLs",
            _build_filtered_payload(set(), allowed_http_urls=set()),
            True,
        ))

    # 2. HTTP 400 recovery sambil tetap mempertahankan 1 card Rich Post
    if err_code == 400:
        has_variants = len(_normalize_video_variants(video_file_id, video_variants)) > 1
        # 2a. Hanya banner + video (tanpa remote still / poster)
        candidates.append((
            "with banner only",
            _build_filtered_payload(failed_urls, allowed_http_urls=set(), include_banner=True, include_poster=False, include_variants=True),
            False,
        ))
        # 2b. Hanya video utama (tanpa secondary video variants yang mungkin ditolak Telegram)
        if has_variants:
            candidates.append((
                "with primary video only",
                _apply_attaches(_build_filtered_payload(
                    failed_urls,
                    allowed_http_urls=set(url_to_attach.keys()),
                    include_banner=True,
                    include_poster=True,
                    include_variants=False,
                )),
                False,
            ))
        # 2c. Video utama + HTML card lengkap tanpa gambar slideshow
        candidates.append((
            "with primary video and HTML card only",
            _build_filtered_payload(failed_urls, allowed_http_urls=set(), include_banner=False, include_poster=False, include_variants=False),
            False,
        ))

    for desc, cand, force_retry in candidates:
        sig = json.dumps(cand, sort_keys=True)
        if not force_retry and sig in seen_sigs:
            continue
        seen_sigs.add(sig)
        logger.warning(f"sendRichMessage: retrying {desc}...")
        res_retry, retry_err, retry_code = await _attempt_send(cand)
        if res_retry:
            _LAST_RICH_POST_ERROR = ""
            return res_retry
        _LAST_RICH_POST_ERROR = f"HTTP {retry_code}: {retry_err}" if retry_code else str(retry_err or "")

    return None


async def async_delete_telegram_message(
    bot_token: str,
    chat_id: Union[int, str],
    message_id: int
) -> Tuple[bool, Optional[str]]:
    """Delete a message from channel using Telegram Bot API deleteMessage.

    Returns:
        (True, None) if deleted successfully (or already deleted).
        (False, error_description) if deletion failed.
    """
    if not bot_token:
        return False, "BOT_TOKEN tidak tersedia"

    clean_chat = str(chat_id).strip()
    if not clean_chat.startswith("@") and not clean_chat.startswith("-"):
        clean_chat = f"@{clean_chat}"

    url = f"https://api.telegram.org/bot{bot_token}/deleteMessage"
    payload = json.dumps({"chat_id": clean_chat, "message_id": int(message_id)}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"}
    )

    def _sync():
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                if data.get("ok"):
                    return True, None
                desc = data.get("description", "Unknown error")
                if "message to delete not found" in desc.lower():
                    return True, None
                return False, desc
        except urllib.error.HTTPError as he:
            try:
                body = json.loads(he.read().decode("utf-8"))
                desc = body.get("description", f"HTTP {he.code}")
                if "message to delete not found" in desc.lower():
                    return True, None
                return False, desc
            except Exception:
                return False, f"HTTP {he.code}"
        except Exception as e:
            return False, str(e)

    return await asyncio.to_thread(_sync)


async def async_delete_telegram_messages(
    bot_token: str,
    chat_id: Union[int, str],
    message_ids: List[int]
) -> Tuple[bool, Optional[str]]:
    """Delete multiple messages using Telegram Bot API deleteMessages with deleteMessage fallback."""
    if not bot_token:
        return False, "BOT_TOKEN tidak tersedia"
    if not message_ids:
        return True, None

    clean_chat = str(chat_id).strip()
    if not clean_chat.startswith("@") and not clean_chat.startswith("-"):
        clean_chat = f"@{clean_chat}"

    # Coba batch deleteMessages (Bot API 7.0+)
    url_batch = f"https://api.telegram.org/bot{bot_token}/deleteMessages"
    payload_batch = json.dumps({"chat_id": clean_chat, "message_ids": [int(m) for m in message_ids]}).encode("utf-8")
    req_batch = urllib.request.Request(url_batch, data=payload_batch, headers={"Content-Type": "application/json"})

    def _sync_batch():
        try:
            with urllib.request.urlopen(req_batch, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                if data.get("ok"):
                    return True, None
                return False, data.get("description", "deleteMessages failed")
        except Exception as e:
            return False, str(e)

    ok, err = await asyncio.to_thread(_sync_batch)
    if ok:
        return True, None

    # Fallback ke deleteMessage per id
    any_deleted = False
    last_err = err
    for mid in message_ids:
        s_ok, s_err = await async_delete_telegram_message(bot_token, clean_chat, mid)
        if s_ok:
            any_deleted = True
        else:
            last_err = s_err

    return any_deleted, last_err


async def async_delete_channel_post(
    client: Any,
    bot_token: Optional[str],
    chat_id: Union[int, str],
    message_ids: Union[int, List[int]]
) -> Tuple[bool, Optional[str]]:
    """Delete message(s) from channel trying Bot API HTTP first, then Pyrogram MTProto fallback.

    Returns:
        (True, None) on success.
        (False, error_reason) on failure.
    """
    clean_chat = str(chat_id).strip()
    if not clean_chat.startswith("@") and not clean_chat.startswith("-"):
        clean_chat = f"@{clean_chat}"

    m_list = [message_ids] if isinstance(message_ids, int) else list(message_ids)
    if not m_list:
        return True, None

    last_err: Optional[str] = None

    # 1. Coba via HTTP Bot API deleteMessages/deleteMessage (paling andal untuk bot)
    if bot_token:
        ok, err = await async_delete_telegram_messages(bot_token, clean_chat, m_list)
        if ok:
            logger.info(f"Berhasil menghapus pesan {m_list} dari {clean_chat} via Bot API")
            return True, None
        last_err = err
        logger.warning(f"Bot API deleteMessages {m_list} di {clean_chat} gagal: {err}")

    # 2. Coba via Pyrogram client MTProto sebagai fallback
    if client:
        try:
            await client.delete_messages(chat_id=clean_chat, message_ids=m_list)
            logger.info(f"Berhasil menghapus pesan {m_list} dari {clean_chat} via Pyrogram")
            return True, None
        except Exception as pe:
            pe_str = str(pe)
            if "message to delete not found" in pe_str.lower() or "MESSAGE_ID_INVALID" in pe_str:
                return True, None
            last_err = pe_str
            logger.warning(f"Pyrogram delete_messages {m_list} di {clean_chat} gagal: {pe}")

    return False, last_err


