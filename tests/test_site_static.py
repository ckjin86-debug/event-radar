import json
from pathlib import Path
import pytest


def test_site_json_files_exist_and_valid():
    site_dir = Path("site")
    events_file = site_dir / "data" / "events.json"
    details_file = site_dir / "data" / "event_details.json"
    meta_file = site_dir / "data" / "metadata.json"

    assert events_file.exists()
    assert details_file.exists()
    assert meta_file.exists()

    events = json.loads(events_file.read_text(encoding="utf-8"))
    assert isinstance(events, list)
    if events:
        first = events[0]
        required_keys = ["event_id", "d_day", "country", "ticker", "company", "event_type", "event_date", "relation_grade", "event_score", "status"]
        for k in required_keys:
            assert k in first

    details = json.loads(details_file.read_text(encoding="utf-8"))
    assert isinstance(details, dict)

    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    assert "generated_at" in meta
    assert "version" in meta


def test_no_secrets_in_site_directory():
    site_dir = Path("site")
    forbidden = ["api_key", "client_secret", "refresh_token", "password", "private_key"]

    # site/data/event_details.json(약 70MB)처럼 큰 파일도 있다. 파일을 통째로
    # 읽어 lower()를 또 만들면 메모리가 두 배로 들어 테스트가 MemoryError로
    # 죽는다(2026-12-15 로컬 실측). 1MB씩 잘라 읽어 검사해도 결과는 같다.
    chunk_size = 1 << 20
    overlap = max(len(word) for word in forbidden) - 1
    for file_path in site_dir.rglob("*"):
        if not file_path.is_file():
            continue
        tail = ""
        with file_path.open("r", encoding="utf-8", errors="ignore") as handle:
            while True:
                chunk = handle.read(chunk_size)
                if not chunk:
                    break
                content = (tail + chunk).lower()
                for secret_word in forbidden:
                    assert secret_word not in content, (
                        f"Found secret word '{secret_word}' in public site file: {file_path}"
                    )
                tail = chunk[-overlap:] if overlap > 0 else ""
