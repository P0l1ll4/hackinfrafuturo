"""Harness E2E que invoca el worker automático Top 3 real con servidor HTTP local y Apify simulado."""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

MODULE_ROOT = Path(__file__).resolve().parent.parent.parent
if str(MODULE_ROOT) not in sys.path:
    sys.path.insert(0, str(MODULE_ROOT))

from worker.apify_client_wrapper import (
    PROFILE_ACTOR_ID,
    SEARCH_ACTOR_ID,
    ApifyInstagramScraper,
)
from worker.main import run_worker
from worker.normalizer import POST_ACTOR_ID, REEL_ACTOR_ID

MINIMAL_VALID_JPEG = bytes(
    [
        0xFF, 0xD8, 0xFF, 0xE0, 0x00, 0x10, 0x4A, 0x46, 0x49, 0x46, 0x00, 0x01,
        0x01, 0x00, 0x00, 0x01, 0x00, 0x01, 0x00, 0x00, 0xFF, 0xDB, 0x00, 0x43,
        0x00, 0x08, 0x06, 0x06, 0x07, 0x06, 0x05, 0x08, 0x07, 0x07, 0x07, 0x09,
        0x09, 0x08, 0x0A, 0x0C, 0x14, 0x0D, 0x0C, 0x0B, 0x0B, 0x0C, 0x19, 0x12,
        0x13, 0x0F, 0x14, 0x1D, 0x1A, 0x1F, 0x1E, 0x1D, 0x1A, 0x1C, 0x1C, 0x20,
        0x24, 0x2E, 0x27, 0x20, 0x22, 0x2C, 0x23, 0x1C, 0x1C, 0x28, 0x37, 0x29,
        0x2C, 0x30, 0x31, 0x34, 0x34, 0x34, 0x1F, 0x27, 0x39, 0x3D, 0x38, 0x32,
        0x3C, 0x2E, 0x33, 0x34, 0x32, 0xFF, 0xC0, 0x00, 0x0B, 0x08, 0x00, 0x01,
        0x00, 0x01, 0x01, 0x01, 0x11, 0x00, 0xFF, 0xC4, 0x00, 0x14, 0x00, 0x01,
        0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
        0x00, 0x00, 0x00, 0x08, 0xFF, 0xC4, 0x00, 0x14, 0x10, 0x01, 0x00, 0x00,
        0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
        0x00, 0x00, 0xFF, 0xDA, 0x00, 0x08, 0x01, 0x01, 0x00, 0x00, 0x3F, 0x00,
        0x37, 0xFF, 0xD9,
    ]
)


class _ImageHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(MINIMAL_VALID_JPEG)))
        self.end_headers()
        self.wfile.write(MINIMAL_VALID_JPEG)

    def log_message(self, format: str, *args: Any) -> None:
        return


@dataclass
class _StubRun:
    status: str
    default_dataset_id: str


class _StubApifyClient:
    def __init__(self, image_base_url: str, should_fail: bool = False) -> None:
        self._image_base_url = image_base_url
        self._should_fail = should_fail

    def actor(self, actor_id: str) -> Any:
        client = self

        class _Actor:
            def call(self, *, run_input: dict[str, Any]) -> _StubRun:
                if client._should_fail:
                    raise RuntimeError("Simulated critical Apify failure")
                return _StubRun(status="SUCCEEDED", default_dataset_id=actor_id)

        return _Actor()

    def dataset(self, dataset_id: str) -> Any:
        image_url = f"{self._image_base_url}/thumb.jpg"

        class _Dataset:
            def iterate_items(self) -> list[dict[str, Any]]:
                if dataset_id == SEARCH_ACTOR_ID:
                    return [
                        {"username": "vet_privada", "fullName": "Privada", "isPrivate": True, "followersCount": 90000},
                        {"username": "vet_cuarta", "fullName": "Vet Cuarta", "isPrivate": False, "followersCount": 1800},
                        {"username": "vet_top2", "fullName": "Vet Top 2", "isPrivate": False},
                        {"username": "vet_top1", "fullName": "Clínica Vet Top 1", "isPrivate": False, "followersCount": 31000},
                        {"username": "vet_top3", "fullName": "Vet Top 3", "isPrivate": False, "followersCount": 7500},
                    ]
                if dataset_id == PROFILE_ACTOR_ID:
                    return [
                        {"username": "vet_top2", "fullName": "Clínica Vet Top 2", "private": False, "followersCount": 18200}
                    ]
                if dataset_id == POST_ACTOR_ID:
                    return [
                        {
                            "ownerUsername": "vet_top1",
                            "shortCode": "C9xYz123AbC",
                            "url": "https://www.instagram.com/p/C9xYz123AbC/",
                            "type": "Video",
                            "timestamp": "2026-12-01T15:30:00Z",
                            "caption": "Campaña de vacunación #veterinaria #santiago",
                            "displayUrl": image_url,
                            "likesCount": 450,
                            "commentsCount": 32,
                        },
                        {
                            "ownerUsername": "vet_top2",
                            "shortCode": "GImage001",
                            "url": "https://www.instagram.com/p/GImage001/",
                            "type": "GraphImage",
                            "timestamp": "2026-11-30T11:00:00Z",
                            "caption": "Horario de atención",
                            "displayUrl": image_url,
                            "likesCount": None,
                            "commentsCount": None,
                        },
                    ]
                if dataset_id == REEL_ACTOR_ID:
                    return [
                        {
                            "ownerUsername": "vet_top1",
                            "shortCode": "C9xYz123AbC",
                            "url": "https://www.instagram.com/p/C9xYz123AbC/",
                            "type": "Clips",
                            "timestamp": "2026-12-01T15:30:00Z",
                            "caption": "Campaña de vacunación #veterinaria #santiago",
                            "displayUrl": image_url,
                            "likesCount": 450,
                            "commentsCount": 32,
                            "sharesCount": 115,
                            "videoPlayCount": 8200,
                        }
                    ]
                return []

        return _Dataset()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--pyme-type", required=True)
    parser.add_argument("--city", required=True)
    parser.add_argument("--mode", default="both")
    parser.add_argument("--data-dir", required=True)
    parser.add_argument("--ttl-days", type=int, default=30)
    parser.add_argument("--max-posts", type=int, default=10)
    parser.add_argument("--search-limit", type=int, default=15)
    args = parser.parse_args()

    counter_file = os.getenv("TEST_CALL_COUNTER_FILE")
    if counter_file:
        with open(counter_file, "a", encoding="utf-8") as handle:
            handle.write("invoked\n")

    delay_ms = int(os.getenv("TEST_WORKER_DELAY_MS", "0"))
    if delay_ms > 0:
        time.sleep(delay_ms / 1000.0)

    should_fail = os.getenv("TEST_WORKER_FAIL", "0") == "1"

    server = HTTPServer(("127.0.0.1", 0), _ImageHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        scraper = ApifyInstagramScraper(
            max_posts_per_profile=args.max_posts,
            top_competitors=3,
            discovery_search_limit=args.search_limit,
            client=_StubApifyClient(f"http://127.0.0.1:{port}", should_fail=should_fail),
        )
        base_dir = Path(args.data_dir).resolve().parent
        result = run_worker(
            pyme_type=args.pyme_type,
            city=args.city,
            mode=args.mode,
            data_dir=args.data_dir,
            base_dir=base_dir,
            ttl_days=args.ttl_days,
            max_posts_per_profile=args.max_posts,
            top_competitors=3,
            discovery_search_limit=args.search_limit,
            scraper=scraper,
        )
        sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
        return 0
    except Exception as exc:
        sys.stderr.write(json.dumps({"status": "failed", "error": str(exc)}) + "\n")
        return 1
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    raise SystemExit(main())
