"""`site/data/event_details.json` 을 배포 직전에 준비한다.

배경(2026-12-17 P0)
-------------------
`site/data/event_details.json` 은 89MB(하루 +4.7MB)까지 커져 GitHub 의 100MB
파일 푸시 하드 리밋에 2~3일 안에 걸릴 상태였다. 그래서 저장소에는 1/8 크기의
`event_details.json.gz` 만 커밋하고, 평문 JSON 은 파이프라인이 만드는 산출물로
둔다(.gitignore).

브라우저는 평문 `data/event_details.json` 을 그대로 fetch 하므로(계약 불변),
Pages 아티팩트를 올리기 전에 이 스크립트로 gz 를 풀어 놓는다. 파이프라인이
방금 만든 평문이 이미 있으면 아무것도 하지 않는다.

사용:
    python scripts/materialize_site_data.py          # site/data 기준
    python scripts/materialize_site_data.py --check  # 없으면 exit 1
"""

from __future__ import annotations

import argparse
import gzip
import shutil
import sys
from pathlib import Path

DEFAULT_SITE_DIR = Path(__file__).resolve().parent.parent / "site"
DETAILS_NAME = "event_details.json"


def materialize(site_dir: Path = DEFAULT_SITE_DIR, *, verbose: bool = True) -> Path | None:
    """평문 JSON 을 보장하고 그 경로를 돌려준다(자료가 없으면 None)."""
    data_dir = Path(site_dir) / "data"
    plain = data_dir / DETAILS_NAME
    packed = data_dir / f"{DETAILS_NAME}.gz"
    if plain.exists():
        if verbose:
            print(f"[site-data] 평문 준비됨: {plain} ({plain.stat().st_size / 1048576:.1f} MB)")
        return plain
    if not packed.exists():
        if verbose:
            print(f"[site-data] {DETAILS_NAME} 도 .gz 도 없음 — 건너뜀")
        return None
    data_dir.mkdir(parents=True, exist_ok=True)
    with gzip.open(packed, "rb") as source, open(plain, "wb") as target:
        shutil.copyfileobj(source, target)
    if verbose:
        print(
            f"[site-data] {packed.name} → {plain.name} "
            f"({plain.stat().st_size / 1048576:.1f} MB)"
        )
    return plain


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site-dir", default=str(DEFAULT_SITE_DIR))
    parser.add_argument(
        "--check",
        action="store_true",
        help="평문이 준비되지 않으면 실패로 끝난다(Pages 배포 전 점검용).",
    )
    args = parser.parse_args(argv)
    path = materialize(Path(args.site_dir))
    if path is None and args.check:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
