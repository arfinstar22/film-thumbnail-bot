"""Tests for Feature 1 (Smart Search & Fuzzy Matching) and Feature 2 (TMDb API Integration)."""
import os
import sys
import tempfile
import sqlite3
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bot.services.metadata.cache import (
    MetadataCache,
    calculate_search_relevance,
    normalize_movie_title_and_year,
    is_invalid_movie_title
)
from bot.services.metadata.tmdb import TMDbService
from bot.services.metadata.rating import MovieRatingService
from bot.services.metadata.engine import MetadataEngine
from bot.services.metadata.banner import BannerGenerator


class TestSmartSearchAndFuzzyMatching(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp_dir.name, "test_films.db")
        self.cache = MetadataCache(db_path=self.db_path)

        # Populate sample movie catalog
        self.sample_movies = [
            {
                "title": "Pengabdi Setan",
                "year": 2017,
                "rating": "7.0 / 10 • IMDb",
                "genre": "Horor, Misteri",
                "quality": "1080p",
                "channel_username": "film_indonesia1",
                "message_id": 101,
                "caption": "🎬 Pengabdi Setan (2017)\n⭐ Rating: 7.0\n🎭 Genre: Horor\nSutradara: Joko Anwar\nPemeran: Tara Basro, Bront Palarae\nSinopsis: Sebuah keluarga diteror entitas misterius."
            },
            {
                "title": "Pengabdi Setan 2: Communion",
                "year": 2022,
                "rating": "6.8 / 10 • IMDb",
                "genre": "Horor",
                "quality": "1080p",
                "channel_username": "film_indonesia1",
                "message_id": 102,
                "caption": "🎬 Pengabdi Setan 2 (2022)\nSutradara: Joko Anwar\nPemeran: Tara Basro, Ratu Felisha"
            },
            {
                "title": "Agak Laen",
                "year": 2024,
                "rating": "7.6 / 10 • IMDb",
                "genre": "Komedi, Horor",
                "quality": "1080p",
                "channel_username": "film_indonesia1",
                "message_id": 103,
                "caption": "🎬 Agak Laen (2024)\n🎭 Genre: Komedi\nPemeran: Boris Bokir, Indra Jegel, Bene Dion, Oki Rengga"
            },
            {
                "title": "Dilan 1990",
                "year": 2018,
                "rating": "7.2 / 10 • IMDb",
                "genre": "Romantis, Drama",
                "quality": "1080p",
                "channel_username": "film_indonesia1",
                "message_id": 104,
                "caption": "🎬 Dilan 1990 (2018)\nPemeran: Iqbaal Ramadhan, Vanesha Prescilla"
            },
            {
                "title": "Habibie & Ainun",
                "year": 2012,
                "rating": "7.6 / 10 • IMDb",
                "genre": "Drama, Biografi",
                "quality": "1080p",
                "channel_username": "film_indonesia1",
                "message_id": 105,
                "caption": "🎬 Habibie & Ainun (2012)\nSutradara: Faozan Rizal\nPemeran: Reza Rahadian, Bunga Citra Lestari\nSinopsis: Kisah cinta BJ Habibie dan Ainun."
            }
        ]

        for m in self.sample_movies:
            self.cache.save_movie_post(
                title=m["title"],
                year=m["year"],
                rating=m["rating"],
                genre=m["genre"],
                quality=m["quality"],
                channel_username=m["channel_username"],
                message_id=m["message_id"],
                caption=m["caption"]
            )

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_exact_search(self):
        results = self.cache.search_catalog("Agak Laen", limit=5)
        self.assertTrue(len(results) >= 1)
        self.assertEqual(results[0]["title"], "Agak Laen")
        self.assertFalse(results[0]["_is_fuzzy"])

    def test_fuzzy_search_with_typo(self):
        # User misspells 'Pengabdi Setan' as 'pengadi setan'
        results, suggestion = self.cache.search_catalog_with_suggestion("pengadi setan", limit=5)
        self.assertTrue(len(results) >= 1)
        self.assertIn("Pengabdi Setan", results[0]["title"])
        self.assertTrue(results[0]["_is_fuzzy"])
        self.assertIsNotNone(suggestion)
        self.assertIn("Pengabdi Setan", suggestion)

    def test_fuzzy_search_vowel_swap(self):
        # User types 'agak lain' instead of 'Agak Laen'
        results, suggestion = self.cache.search_catalog_with_suggestion("agak lain", limit=5)
        self.assertTrue(len(results) >= 1)
        self.assertEqual(results[0]["title"], "Agak Laen")

    def test_search_by_actor_in_caption(self):
        # Search by actor 'Reza Rahadian' -> should match 'Habibie & Ainun'
        results = self.cache.search_catalog("Reza Rahadian", limit=5)
        self.assertTrue(len(results) >= 1)
        self.assertEqual(results[0]["title"], "Habibie & Ainun")

    def test_search_by_director_in_caption(self):
        # Search by director 'Joko Anwar' -> should return Pengabdi Setan
        results = self.cache.search_catalog("Joko Anwar", limit=5)
        self.assertTrue(len(results) >= 1)
        titles = [r["title"] for r in results]
        self.assertTrue(any("Pengabdi Setan" in t for t in titles))

    def test_find_existing_movie_typo_protection(self):
        # Check that typing with a typo still identifies the existing movie to prevent duplicates
        found = self.cache.find_existing_movie("Pengadi Setan", 2017, "film_indonesia1")
        self.assertIsNotNone(found)
        self.assertEqual(found["title"], "Pengabdi Setan")

    def test_rasuk_vs_para_perasuk_not_duplicate(self):
        # Catalog has Rasuk (2018)
        self.cache.save_movie_post(
            title="Rasuk",
            year=2018,
            rating="3.9",
            genre="Horor",
            quality="1080p",
            channel_username="film_indonesia1",
            message_id=999,
            caption="Rasuk (2018)"
        )

        # Checking Para Perasuk (2026) must NOT match Rasuk (2018)
        found1 = self.cache.find_existing_movie("Para.Perasuk.2026.WEB.DL.720p.mp4", 2026, "film_indonesia1")
        self.assertIsNone(found1)

        found2 = self.cache.find_existing_movie("Para Perasuk", 2026, "film_indonesia1")
        self.assertIsNone(found2)

        # Even without explicit year passed, filename contains 2026 and title is distinct
        found3 = self.cache.find_existing_movie("Para.Perasuk.2026.WEB.DL.720p.mp4", None, "film_indonesia1")
        self.assertIsNone(found3)

        # Sequel Rasuk 2 (2020) must NOT be flagged as duplicate of Rasuk (2018)
        found_sequel = self.cache.find_existing_movie("Rasuk 2", 2020, "film_indonesia1")
        self.assertIsNone(found_sequel)

        # True duplicate of Rasuk (2018) must still be found
        found_exact = self.cache.find_existing_movie("Rasuk", 2018, "film_indonesia1")
        self.assertIsNotNone(found_exact)
        self.assertEqual(found_exact["title"], "Rasuk")

    def test_dilan_franchise_sequels_not_duplicates(self):
        # Catalog already has Dilan 1990 (2018) in setUp (message_id 104)
        # 1. Dilan 1991 (2019) must NOT match Dilan 1990 (2018)
        found1 = self.cache.find_existing_movie("DILAN 1991", 2019, "film_indonesia1")
        self.assertIsNone(found1)

        # 2. Filename style for Dilan 1991 must NOT match
        found2 = self.cache.find_existing_movie("Dilan.1991.2019.720p.NF.WEB.DL.AAC2.0.x264.SEIKEL.mkv", 2019, "film_indonesia1")
        self.assertIsNone(found2)

        # 3. Dilan 1983 (2024) must NOT match
        found3 = self.cache.find_existing_movie("Dilan 1983: Wo Ai Ni", 2024, "film_indonesia1")
        self.assertIsNone(found3)

        # 4. Ancika 1995 (2024) must NOT match
        found4 = self.cache.find_existing_movie("Ancika: Dia yang Bersamaku 1995", 2024, "film_indonesia1")
        self.assertIsNone(found4)

        # 5. True duplicate of Dilan 1990 (2018) MUST be found
        found_exact = self.cache.find_existing_movie("Dilan 1990", 2018, "film_indonesia1")
        self.assertIsNotNone(found_exact)
        self.assertEqual(found_exact["message_id"], 104)

    def test_kawin_kontrak_vs_kawin_kontrak_lagi_not_duplicate(self):
        # Save Kawin Kontrak (2008) in catalog
        self.cache.save_movie_post(
            title="Kawin Kontrak",
            year=2008,
            rating="6.0",
            genre="Komedi, Romantis",
            quality="1080p",
            channel_username="film_indonesia1",
            message_id=2753,
            caption="Kawin Kontrak (2008)"
        )

        # 1. Kawin Kontrak Lagi (2008) must NOT be detected as duplicate of Kawin Kontrak (2008)
        found_lagi = self.cache.find_existing_movie("Kawin Kontrak Lagi", 2008, "film_indonesia1")
        self.assertIsNone(found_lagi)

        # 2. Filename style for Kawin Kontrak Lagi must NOT match
        found_file = self.cache.find_existing_movie("Kawin.Kontrak.Lagi.2008.1080p.WEB-DL.mkv", 2008, "film_indonesia1")
        self.assertIsNone(found_file)

        # 3. Check duplicate movie alias
        dup = self.cache.check_duplicate_movie("film_indonesia1", "Kawin Kontrak Lagi", 2008)
        self.assertIsNone(dup)

        # 4. Exact match for Kawin Kontrak (2008) must still be found
        found_orig = self.cache.find_existing_movie("Kawin Kontrak", 2008, "film_indonesia1")
        self.assertIsNotNone(found_orig)
        self.assertEqual(found_orig["message_id"], 2753)

        # 5. Sequel tag extraction
        from bot.services.metadata.cache import extract_movie_sequel_tag
        self.assertIsNone(extract_movie_sequel_tag("Kawin Kontrak"))
        self.assertEqual(extract_movie_sequel_tag("Kawin Kontrak Lagi"), "lagi")
        self.assertEqual(extract_movie_sequel_tag("Kawin Kontrak 3"), "3")

        # 6. Collection part matching in handlers
        from bot.handlers import _is_same_collection_part
        self.assertFalse(_is_same_collection_part("Kawin Kontrak", 2008, "Kawin Kontrak Lagi", 2008))
        self.assertTrue(_is_same_collection_part("Kawin Kontrak Lagi", 2008, "Kawin Kontrak Lagi", 2008))
        self.assertTrue(_is_same_collection_part("Kawin Kontrak", 2008, "Kawin Kontrak", 2008))

    def test_delete_movie_posts_removes_from_search(self):
        # Movie 103 is Agak Laen
        results_before = self.cache.search_catalog("agak laen")
        self.assertTrue(any(r["title"] == "Agak Laen" for r in results_before))

        # Delete message_id 103
        affected = self.cache.delete_movie_posts([103], channel_username="film_indonesia1")
        self.assertIn("film_indonesia1", affected)

        # Search should no longer return Agak Laen
        results_after = self.cache.search_catalog("agak laen")
        self.assertFalse(any(r["title"] == "Agak Laen" for r in results_after))

    def test_delete_movie_by_title_removes_from_search(self):
        # Movie 101 is Pengabdi Setan
        results_before = self.cache.search_catalog("Pengabdi Setan")
        self.assertTrue(any(r["title"] == "Pengabdi Setan" for r in results_before))

        # Delete by title
        affected = self.cache.delete_movie_by_title("Pengabdi Setan", channel_username="film_indonesia1")
        self.assertIn("film_indonesia1", affected)

        # Search should no longer return Pengabdi Setan (2017), only Pengabdi Setan 2
        results_after = self.cache.search_catalog("Pengabdi Setan")
        self.assertFalse(any(r["title"] == "Pengabdi Setan" and r.get("year") == 2017 for r in results_after))

    def test_is_invalid_movie_title(self):
        self.assertTrue(is_invalid_movie_title("PUSAT FILM INDONESIA"))
        self.assertTrue(is_invalid_movie_title("Akan Ada Pembaruan Tampilan, Nih Stay Tuned Terus Dan Tunggu Update Selanjutnya!"))
        self.assertTrue(is_invalid_movie_title("KATALOG KOLEKSI FILM • UPDATE RESMI"))
        self.assertTrue(is_invalid_movie_title("Buka Katalog Lengkap"))
        self.assertFalse(is_invalid_movie_title("Agak Laen"))
        self.assertFalse(is_invalid_movie_title("Pengabdi Setan"))
        self.assertFalse(is_invalid_movie_title("Suzzanna Santet Dosa Di Atas Dosa"))
        self.assertFalse(is_invalid_movie_title("Yang.Patah.Tumbuh.Yang.Hilang.Berganti.2022"))
        # Judul panjang (>85 karakter) tanpa tahun di argumen title tetap valid jika bukan kalimat chat
        self.assertFalse(is_invalid_movie_title(
            "Yang Patah Tumbuh Yang Hilang Berganti Bagian Kedua Perjalanan Menuju Senja Abadi Di Kota Tua"
        ))
        self.assertFalse(is_invalid_movie_title(
            "Judul Panjang Tanpa Tahun Di Dalam Title Itu Sendiri Tapi Caption Punya Tahun Rilis",
            caption="🎬 Judul Film (2022)\n🗓️ Tahun : 2022"
        ))
        # Kalimat percakapan / pengumuman panjang tetap ditolak
        self.assertTrue(is_invalid_movie_title(
            "Mohon maaf guys admin baru saja memperbarui server bot hari ini silakan tunggu informasi selanjutnya dari kami ya terima kasih"
        ))

    def test_purge_invalid_catalog_entries(self):
        conn = self.cache._conn()
        self.cache._ensure_catalog_table(conn)
        conn.execute("""
            INSERT INTO movie_catalog (title, year, channel_username, message_id)
            VALUES
            ('PUSAT FILM INDONESIA', NULL, 'film_indonesia1', 1250),
            ('Akan Ada Pembaruan Tampilan, Nih Stay Tuned Terus Dan Tunggu Update Selanjutnya!', NULL, 'film_indonesia1', 1204),
            ('Suzzanna Santet Dosa Di Atas Dosa', 2026, 'film_indonesia1', 1205)
        """)
        conn.commit()

        purged = self.cache.purge_invalid_catalog_entries("film_indonesia1")
        self.assertEqual(purged, 2)

        cur = conn.execute("SELECT title, message_id FROM movie_catalog WHERE message_id IN (1250, 1204, 1205)")
        rows = cur.fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "Suzzanna Santet Dosa Di Atas Dosa")
        self.assertEqual(rows[0][1], 1205)

    def test_save_movie_post_rejects_invalid_title(self):
        self.cache.save_movie_post(
            title="PUSAT FILM INDONESIA",
            channel_username="film_indonesia1",
            message_id=9999
        )
        conn = self.cache._conn()
        cur = conn.execute("SELECT id FROM movie_catalog WHERE message_id = 9999")
        self.assertIsNone(cur.fetchone())

    def test_sync_collection_sibling_posts_updates_sibling_links(self):
        import asyncio
        from unittest.mock import AsyncMock, MagicMock, patch
        from bot.handlers import sync_collection_sibling_posts

        conn = self.cache._conn()
        self.cache._ensure_catalog_table(conn)
        orig_cap = (
            "<details>\n"
            "<summary>🗺️ Urutan Nonton: Seri Ayo</summary>\n"
            "1️⃣ Ayo Putus (2022)<br/>\n"
            "2️⃣ <b>Ayo Balikan (2024)</b> 📍 <i>(Film Ini)</i>\n"
            "</details>"
        )
        self.cache.save_movie_post(
            title="Ayo Balikan",
            year=2024,
            channel_username="film_indonesia1",
            message_id=1376,
            caption=orig_cap,
            file_id="dummy_video_file_id"
        )
        self.cache.save_movie_post(
            title="Ayo Putus",
            year=2022,
            channel_username="film_indonesia1",
            message_id=1379
        )

        mock_msg = MagicMock()
        mock_msg.caption = orig_cap
        mock_msg.reply_markup = None
        mock_msg.video = MagicMock(file_id="dummy_video_file_id")

        mock_client = MagicMock()
        mock_client.get_messages = AsyncMock(return_value=mock_msg)
        mock_client.edit_message_caption = AsyncMock()

        collection = {
            "name": "Seri Ayo",
            "parts": [
                {"title": "Ayo Putus", "year": 2022},
                {"title": "Ayo Balikan", "year": 2024}
            ]
        }

        with patch("bot.handlers._engine.cache", self.cache), \
             patch("bot.handlers.BOT_TOKEN", ""):
            asyncio.run(
                sync_collection_sibling_posts(
                    client=mock_client,
                    channel_username="film_indonesia1",
                    new_title="Ayo Putus",
                    new_year=2022,
                    new_message_id=1379,
                    collection=collection
                )
            )

        mock_client.edit_message_caption.assert_awaited_once()
        call_args = mock_client.edit_message_caption.call_args[1]
        self.assertEqual(call_args["chat_id"], "film_indonesia1")
        self.assertEqual(call_args["message_id"], 1376)
        self.assertIn('<a href="https://t.me/film_indonesia1/1379">Ayo Putus (2022)</a>', call_args["caption"])
        self.assertIn('2️⃣ <b>Ayo Balikan (2024)</b> 📍 <i>(Film Ini)</i>', call_args["caption"])

    def test_sync_collection_kodrat_qodrat_transliteration_and_old_link_replacement(self):
        """Verifies:
        1. Qodrat (TMDb) matches Kodrat (uploaded title) via transliteration
        2. Sibling's old link (e.g. #855) is replaced with the newly uploaded message ID (#2313)
        3. Video post expandable blockquote is updated cleanly
        """
        import asyncio
        from unittest.mock import AsyncMock, MagicMock, patch
        from bot.handlers import sync_collection_sibling_posts
        from bot.services.metadata.caption import CaptionGenerator

        conn = self.cache._conn()
        self.cache._ensure_catalog_table(conn)

        # Post 1 (Kodrat 2022) in channel with an old link to #855 (or plain text)
        orig_cap = (
            "🎬 <b>KODRAT</b> (2022)\n"
            "⭐ <b>6.4/10</b>\n\n"
            "<blockquote expandable>\n"
            "🗺️ <b>URUTAN NONTON: SERI QODRAT UNIVERSE</b>\n"
            "1️⃣ <b>Qodrat (2022)</b> 📍 <i>(Film Ini)</i>\n"
            '2️⃣ <a href="https://t.me/film_indonesia1/855">Qodrat 2 (2025)</a>\n'
            "3️⃣ Qodrat 3\n"
            "</blockquote>\n\n"
            "#Kodrat #Film2022"
        )
        self.cache.save_movie_post(
            title="Kodrat",
            year=2022,
            channel_username="film_indonesia1",
            message_id=2310,
            caption=orig_cap,
            file_id="dummy_video_file_id_kodrat"
        )
        # Post 2 (Kodrat 2) just uploaded at msg #2313
        self.cache.save_movie_post(
            title="Kodrat 2",
            year=2025,
            channel_username="film_indonesia1",
            message_id=2313,
            file_id="dummy_video_file_id_kodrat2"
        )

        mock_msg = MagicMock()
        mock_msg.caption = orig_cap
        mock_msg.reply_markup = None
        mock_msg.video = MagicMock(file_id="dummy_video_file_id_kodrat")

        mock_client = MagicMock()
        mock_client.get_messages = AsyncMock(return_value=mock_msg)
        mock_client.edit_message_caption = AsyncMock()

        collection = {
            "name": "Seri Qodrat Universe",
            "parts": [
                {"title": "Qodrat", "year": 2022},
                {"title": "Qodrat 2", "year": 2025},
                {"title": "Qodrat 3", "year": None}
            ]
        }

        with patch("bot.handlers._engine.cache", self.cache), \
             patch("bot.handlers.BOT_TOKEN", ""):
            asyncio.run(
                sync_collection_sibling_posts(
                    client=mock_client,
                    channel_username="film_indonesia1",
                    new_title="Kodrat 2",
                    new_year=2025,
                    new_message_id=2313,
                    collection=collection
                )
            )

        mock_client.edit_message_caption.assert_awaited_once()
        call_args = mock_client.edit_message_caption.call_args[1]
        self.assertEqual(call_args["chat_id"], "film_indonesia1")
        self.assertEqual(call_args["message_id"], 2310)
        # Old link to 855 must be replaced with link to 2313!
        self.assertNotIn("/855", call_args["caption"])
        self.assertIn('<a href="https://t.me/film_indonesia1/2313">Qodrat 2 (2025)</a>', call_args["caption"])
        self.assertIn("1️⃣ <b>Qodrat (2022)</b> 📍 <i>(Film Ini)</i>", call_args["caption"])

        # Also verify CaptionGenerator for Kodrat 2 includes link back to Kodrat 1 (#2310)
        cap_gen = CaptionGenerator(watermark="@film_indonesia1", cache=self.cache)
        meta_kodrat2 = {
            "title": "Kodrat 2",
            "year": 2025,
            "collection": collection,
            "genre": "Horor, Aksi"
        }
        res_cap = cap_gen.generate(meta_kodrat2, custom_watermark="@film_indonesia1", style="article")
        self.assertIn('<a href="https://t.me/film_indonesia1/2310">Qodrat (2022)</a>', res_cap)
        self.assertIn("2️⃣ <b>Qodrat 2 (2025)</b> 📍 <i>(Film Ini)</i>", res_cap)


class TestTMDbService(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp_dir.name, "test_films.db")
        self.cache = MetadataCache(db_path=self.db_path)
        self.tmdb = TMDbService(cache=self.cache, api_key="dummy_test_key")

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_key_resolution_and_status(self):
        self.assertEqual(self.tmdb.get_api_key(), "dummy_test_key")
        self.assertTrue(self.tmdb.is_enabled())

        with unittest.mock.patch.dict(os.environ, {"TMDB_API_KEY": ""}):
            no_key_tmdb = TMDbService(cache=self.cache, api_key=None)
            # Should be disabled when neither arg, env, nor setting is set
            self.assertFalse(no_key_tmdb.is_enabled())

            # Test setting via cache
            self.cache.set_setting("tmdb_api_key", "key_from_db_setting")
            self.assertEqual(no_key_tmdb.get_api_key(), "key_from_db_setting")
            self.assertTrue(no_key_tmdb.is_enabled())

    def test_mock_search_movie_extraction(self):
        mock_search_resp = {
            "results": [
                {
                    "id": 12345,
                    "title": "Pengabdi Setan",
                    "original_title": "Pengabdi Setan",
                    "release_date": "2017-09-28",
                    "popularity": 45.2,
                    "media_type": "movie"
                }
            ]
        }
        mock_details_id = {
            "id": 12345,
            "title": "Pengabdi Setan",
            "original_title": "Pengabdi Setan",
            "release_date": "2017-09-28",
            "vote_average": 7.4,
            "vote_count": 890,
            "genres": [{"id": 27, "name": "Horror"}, {"id": 9648, "name": "Mystery"}],
            "overview": "Setelah sakit aneh selama bertahun-tahun, sang ibu wafat dan teror dimulai.",
            "poster_path": "/abc_poster.jpg",
            "backdrop_path": "/xyz_backdrop.jpg",
            "credits": {
                "crew": [{"job": "Director", "name": "Joko Anwar"}],
                "cast": [{"name": "Tara Basro"}, {"name": "Bront Palarae"}]
            },
            "videos": {
                "results": [
                    {"site": "YouTube", "type": "Trailer", "key": "trailer123"}
                ]
            }
        }

        with patch.object(self.tmdb, "_http_get") as mock_get:
            def side_effect(endpoint, params=None):
                if "search" in endpoint:
                    return mock_search_resp
                return mock_details_id

            mock_get.side_effect = side_effect

            res = self.tmdb.search_movie("Pengabdi Setan", 2017)
            self.assertEqual(res["verified_title"], "Pengabdi Setan")
            self.assertEqual(res["year"], 2017)
            self.assertIn("7.4 / 10 • TMDb", res["rating"])
            self.assertIn("Horor", res["genre"])
            self.assertIn("Misteri", res["genre"])
            self.assertEqual(res["director"], "Joko Anwar")
            self.assertIn("Tara Basro", res["actors"])
            self.assertEqual(res["poster_url"], "https://image.tmdb.org/t/p/w500/abc_poster.jpg")
            self.assertEqual(res["backdrop_url"], "https://image.tmdb.org/t/p/w780/xyz_backdrop.jpg")
            self.assertEqual(res["trailer_url"], "https://www.youtube.com/watch?v=trailer123")
            self.assertEqual(res["source"], "tmdb")

    def test_movie_rating_service_tmdb_priority(self):
        svc = MovieRatingService(cache=self.cache, tmdb_service=self.tmdb)
        fake_tmdb_data = {
            "verified_title": "Agak Laen",
            "rating": "7.6 / 10 • TMDb",
            "genre": "Komedi, Horor",
            "director": "Muhadkly Acho",
            "actors": "Boris Bokir, Indra Jegel",
            "poster_url": "https://image.tmdb.org/t/p/original/poster.jpg",
            "backdrop_url": "https://image.tmdb.org/t/p/original/backdrop.jpg",
            "trailer_url": "https://www.youtube.com/watch?v=agak123",
            "plot": "Empat sahabat pengelola rumah hantu di pasar malam.",
            "source": "tmdb"
        }
        with patch.object(self.tmdb, "search_movie", return_value=fake_tmdb_data):
            res = svc._sync_fetch("Agak Laen", 2024)
            self.assertEqual(res["verified_title"], "Agak Laen")
            self.assertEqual(res["source"], "tmdb")
            self.assertEqual(res["trailer_url"], "https://www.youtube.com/watch?v=agak123")

    def test_banner_generator_with_backdrop(self):
        bg = BannerGenerator()
        meta = {
            "title": "PENGABDI SETAN",
            "year": 2017,
            "rating": "7.4 / 10 • TMDb",
            "genre": "Horor, Misteri",
            "backdrop_url": None,
            "poster_url": None
        }
        banner = bg.create_banner(meta)
        self.assertEqual(banner.size, (1280, 720))

    def test_pick_best_match_rejects_year_mismatch_and_partial_words(self):
        # When searching 'Para Perasuk' (2026), TMDb candidate 'Rasuk' (2018) must be rejected
        candidates = [
            {
                "id": 529123,
                "title": "Rasuk",
                "original_title": "Rasuk",
                "release_date": "2018-06-27",
                "popularity": 12.5
            }
        ]
        match = self.tmdb._pick_best_match(candidates, "Para Perasuk", 2026, False)
        self.assertIsNone(match)

    def test_engine_rejects_year_mismatched_title_hijacking(self):
        import asyncio
        from bot.services.metadata.engine import MetadataEngine
        engine = MetadataEngine()
        fake_mismatched_rate = {
            "verified_title": "Rasuk",
            "year": 2018,
            "rating": "3.9 / 10 • TMDb",
            "genre": "Horor",
            "director": "Ubay Fox",
            "actors": "Shandy Aulia",
            "plot": "Langgir Janaka..."
        }
        with patch.object(engine.rating_service, "get_rating_and_genre", return_value=fake_mismatched_rate):
            res = asyncio.run(engine.process(filename="Para.Perasuk.2026.WEB.DL.720p.mp4"))
            meta = res["metadata"]
            self.assertEqual(meta["title"], "Para Perasuk")
            self.assertEqual(meta["year"], 2026)
            self.assertNotEqual(meta.get("director"), "Ubay Fox")


class TestCatalogAndChannelKeyboard(unittest.TestCase):
    def test_channel_keyboard_converts_switch_inline_current_chat(self):
        from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton
        from bot.handlers import _build_bot_api_reply_markup

        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("⚡ BUKA KATALOG", url="https://telegra.ph/katalog")],
            [InlineKeyboardButton("🔍 Cari Koleksi", switch_inline_query_current_chat="")]
        ])

        # When rendered for channel, switch_inline_query_current_chat must convert to safe url
        payload = _build_bot_api_reply_markup(kb, is_channel=True)
        row2_btn = payload["inline_keyboard"][1][0]
        self.assertNotIn("switch_inline_query_current_chat", row2_btn)
        self.assertTrue(row2_btn["url"].startswith("https://t.me/"))

    def test_catalog_fallback_to_cached_master_path(self):
        from bot.services.metadata.catalog import publish_or_update_telegraph_catalog
        mock_cache = MagicMock()
        mock_cache.get_setting.side_effect = lambda k, d="": "KATALOG-CACHED-123" if "telegraph_path" in k else "token123"

        with patch("bot.services.metadata.catalog._build_and_publish", side_effect=Exception("API Error")):
            res = publish_or_update_telegraph_catalog([{"title": "Test"}], "test_chan", mock_cache)
            self.assertEqual(res, "https://telegra.ph/KATALOG-CACHED-123")


if __name__ == "__main__":
    unittest.main()
