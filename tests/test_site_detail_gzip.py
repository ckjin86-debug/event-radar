"""2026-12-17 P0 — 사이트 상세 JSON 100MB 푸시 거부 대응(평문 untracked + .gz 커밋).

파이프라인은 평문(`event_details.json`)과 `event_details.json.gz` 를 모두 쓰고,
저장소에는 .gz 만 올라간다. Pages 배포 워크플로는 배포 직전에
`scripts/materialize_site_data.py` 로 평문을 풀어 놓는다 — 브라우저·미니앱·
페이퍼 트레이딩이 읽는 경로(`data/event_details.json`)는 그대로다.
"""

import gzip
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from event_radar.export import export_site_data

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 17, 18, 0, 0)


def _export(tmp_path: Path) -> Path:
    export_site_data(
        events=[], revisions=[], event_securities={}, event_scores={},
        event_returns_df=None, strategy_results={}, backtest_summaries={},
        output_dir=tmp_path, collector_status={}, now=NOW,
    )
    return tmp_path


def test_export_writes_plain_and_gzip_details(tmp_path):
    out = _export(tmp_path)
    plain = out / "event_details.json"
    packed = out / "event_details.json.gz"
    assert plain.exists() and packed.exists()
    assert gzip.decompress(packed.read_bytes()) == plain.read_bytes()
    assert json.loads(plain.read_text(encoding="utf-8")) == {}
    # 같은 내용이면 같은 바이트 — mtime 고정으로 불필요한 diff 를 만들지 않는다.
    first = packed.read_bytes()
    _export(tmp_path)
    assert packed.read_bytes() == first


def test_plain_details_json_is_gitignored():
    ignored = subprocess.run(
        ["git", "check-ignore", "-q", "site/data/event_details.json"],
        cwd=ROOT, check=False,
    )
    if not (ROOT / ".git").exists() or ignored.returncode not in (0, 1):
        return  # git 저장소가 아닌 환경(배포 artifact 등)에서는 건너뛴다
    assert ignored.returncode == 0, "평문 event_details.json 은 git 추적에서 빠져야 한다"
    gz_ignored = subprocess.run(
        ["git", "check-ignore", "-q", "site/data/event_details.json.gz"],
        cwd=ROOT, check=False,
    )
    assert gz_ignored.returncode == 1, ".gz 는 커밋 대상이어야 한다"


def test_materialize_script_unpacks_gz_for_pages(tmp_path):
    site_dir = tmp_path / "site"
    data_dir = site_dir / "data"
    data_dir.mkdir(parents=True)
    payload = json.dumps({"ev1": {"event_id": "ev1"}}, ensure_ascii=False).encode("utf-8")
    (data_dir / "event_details.json.gz").write_bytes(
        gzip.compress(payload, 9, mtime=0)
    )

    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "materialize_site_data.py"),
         "--site-dir", str(site_dir), "--check"],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert (data_dir / "event_details.json").read_bytes() == payload


def test_materialize_keeps_existing_plain_file(tmp_path):
    site_dir = tmp_path / "site"
    data_dir = site_dir / "data"
    data_dir.mkdir(parents=True)
    plain = data_dir / "event_details.json"
    plain.write_text('{"fresh": true}', encoding="utf-8")
    (data_dir / "event_details.json.gz").write_bytes(
        gzip.compress(b'{"stale": true}', 9, mtime=0)
    )
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "materialize_site_data.py"),
         "--site-dir", str(site_dir)],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0
    assert plain.read_text(encoding="utf-8") == '{"fresh": true}'


def test_materialize_check_fails_without_details(tmp_path):
    site_dir = tmp_path / "site"
    (site_dir / "data").mkdir(parents=True)
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "materialize_site_data.py"),
         "--site-dir", str(site_dir), "--check"],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 1


def test_detail_page_falls_back_to_gzip_in_the_browser():
    """평문이 없는 배포(site/ 만 체크아웃)에서도 상세 페이지가 열려야 한다."""
    script = (ROOT / "site" / "js" / "event-detail.js").read_text(encoding="utf-8")
    assert 'fetch("data/event_details.json")' in script
    assert 'fetch("data/event_details.json.gz")' in script
    assert 'new DecompressionStream("gzip")' in script
    # 실패한 프라미스를 캐시하면 재시도가 막힌다.
    assert "_detailsPromise = null" in script
