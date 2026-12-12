import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

import src.thumbnail as thumbnail


class ThumbnailRetrievalTests(unittest.TestCase):
    def test_thumbnail_urls_accepts_shorts_links_without_metadata(self):
        urls = thumbnail._thumbnail_urls("https://youtube.com/shorts/UuRxDRZlfqg?is=Tr1XqxvGWjAUgPXo")
        self.assertTrue(urls)
        self.assertTrue(all("UuRxDRZlfqg" in url for url in urls))

    def test_bad_first_candidate_falls_back_to_next_valid_image(self):
        buffer = io.BytesIO()
        Image.new("RGB", (320, 180), "navy").save(buffer, format="JPEG")
        valid_jpeg = buffer.getvalue()

        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                self.close()

        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "preview.jpg"
            with patch.dict("os.environ", {"YOUTUBE_PROXY": ""}, clear=False), patch.object(
                thumbnail, "urlopen", side_effect=[Response(b"not-an-image"), Response(valid_jpeg)]
            ) as mocked:
                ok = thumbnail.download_youtube_thumbnail(
                    {
                        "id": "AbCdEf12345",
                        "thumbnails": [{"url": "https://i.ytimg.com/vi/AbCdEf12345/maxresdefault.jpg", "width": 1280, "height": 720}],
                        "thumbnail": "https://i.ytimg.com/vi/AbCdEf12345/hqdefault.jpg",
                    },
                    target,
                )
            self.assertTrue(ok)
            self.assertEqual(mocked.call_count, 2)
            with Image.open(target) as image:
                self.assertEqual(image.format, "JPEG")
                self.assertEqual(image.size, (320, 180))


if __name__ == "__main__":
    unittest.main()
