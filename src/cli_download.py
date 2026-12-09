"""CLI entry point used by the manual GitHub Actions download workflow."""
import argparse
import os
import tempfile
from pathlib import Path

from src.downloader import download_video, extract_video_info, estimate_quality_sizes, friendly_download_error
from src.repository import append_main_download


def main() -> None:
    parser = argparse.ArgumentParser(description="Download one YouTube video")
    parser.add_argument("--url", default=os.getenv("YOUTUBE_URL"), required=False)
    parser.add_argument("--quality", default=os.getenv("VIDEO_QUALITY", "720"), help="رزولوشن واقعی ویدیو، مانند 360 یا 720 یا 1080")
    args = parser.parse_args()
    if not args.url:
        parser.error("--url or YOUTUBE_URL is required")

    try:
        info = extract_video_info(args.url)
        available = estimate_quality_sizes(info)
        try:
            selected_quality = int(args.quality)
        except ValueError:
            parser.error("کیفیت باید یک عدد مانند 720 باشد.")
        if selected_quality not in available:
            parser.error("کیفیت در این ویدیو موجود نیست. کیفیت‌های واقعی: " + ", ".join(f"{h}p" for h in sorted(available, reverse=True)))
        with tempfile.TemporaryDirectory(prefix="manual-youtube-download-") as tmp:
            file_path = download_video(args.url, selected_quality, tmp)
            saved_path, record, pushed, detail = append_main_download(
                file_path,
                title=str(info.get("title") or "ویدیوی یوتیوب"),
                url=args.url,
                requester_username="TLP",
                requester_name="TLP",
                quality=f"{selected_quality}p",
                media_type="video",
                description=str(info.get("description") or ""),
            )
        print(f"DOWNLOAD_COMPLETE={saved_path}")
        print(f"FILE_SIZE={saved_path.stat().st_size}")
        print(f"GITHUB_ARCHIVE={'OK' if pushed else 'FAILED'}")
        print(f"GITHUB_ARCHIVE_DETAIL={detail}")
        output_file = os.getenv("GITHUB_OUTPUT")
        if output_file:
            with open(output_file, "a", encoding="utf-8") as output:
                output.write(f"file_path={saved_path.relative_to(Path.cwd()).as_posix()}\n")
    except Exception as exc:
        print(f"DOWNLOAD_FAILED={friendly_download_error(exc)}")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
