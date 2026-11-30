"""KoAct(471040) 구성종목 엑셀을 받아 data/471040/ CSV 로 넣는다.

삼성액티브자산운용은 2026-11-20 무렵부터 Cloudflare 로 해외·데이터센터 IP 를
차단한다. GitHub Actions 러너(Azure 미국)와 해외 서버는 403 차단 페이지를 받고,
한국 IP 브라우저만 정상 응답을 받는다. 그래서 밀린 날짜는 한국 IP 에서 엑셀을
내려받아 이 스크립트로 넣는다.

    # 한국 IP 브라우저에서 날짜별로 받은 엑셀 (파일명 무관, 안의 기준일을 읽는다)
    python scripts/import_koact_excel.py ~/Downloads/KoAct*.xls

    # 폴더 안 엑셀 전부
    python scripts/import_koact_excel.py ~/Downloads/koact_20261120.xls ...

엑셀 받는 주소(한국 IP 에서만 열린다):
    https://www.samsungactive.co.kr/excel_pdf.do?fId=2ETFL3&gijunYMD=YYYYMMDD

같은 날짜 파일이 이미 있으면 --force 없이는 건너뛴다.
"""

from __future__ import annotations

import argparse
import re
import sys
import warnings
from pathlib import Path

import pandas as pd

from config import DATA_DIR
from sources import _from_tabular

TICKER = "471040"
DATE_RE = re.compile(r"(20\d{2})[/\-.]?(\d{2})[/\-.]?(\d{2})")


def read_base_date(path: Path) -> str | None:
    """엑셀 안의 기준일을 읽는다 (보통 둘째 줄 '2026/11/20')."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")   # xlrd 엔진 deprecation 경고 소음 제거
            head = pd.read_excel(path, sheet_name=0, header=None, nrows=6)
    except Exception:
        return None
    for cell in head.to_numpy().ravel()[:12]:
        m = DATE_RE.fullmatch(str(cell).strip())
        if m:
            return "".join(m.groups())
    return None


def import_one(path: Path, force: bool) -> tuple[str, str]:
    date = read_base_date(path)
    if date is None:
        return "", "기준일을 찾지 못함"

    out = DATA_DIR / TICKER / f"{date}.csv"
    if out.exists() and not force:
        return date, "이미 있음 (건너뜀)"

    df = _from_tabular(path.read_bytes(), f"KoAct {date} 엑셀")
    if df.empty:
        return date, "구성종목 표를 찾지 못함"

    out.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(out, index=False, encoding="utf-8-sig")
    return date, f"{len(df)}종목 · 비중합 {df['비중'].sum():.2f}% → {out.name}"


def main() -> int:
    ap = argparse.ArgumentParser(description="KoAct 엑셀 → data/471040 CSV")
    ap.add_argument("files", nargs="+", help="내려받은 엑셀 경로 (여러 개 가능)")
    ap.add_argument("--force", action="store_true", help="같은 날짜 파일도 덮어쓰기")
    args = ap.parse_args()

    done = 0
    for raw in args.files:
        p = Path(raw).expanduser()
        if not p.exists():
            print(f"   {p}: 파일이 없습니다")
            continue
        date, note = import_one(p, args.force)
        print(f"   {date or '????'}  {p.name}  {note}")
        if "건너뜀" not in note and "못함" not in note and "없습니다" not in note:
            done += 1

    print(f"\n[가져오기 완료] 신규 저장 {done}건")
    print("다음: python scripts/validate.py && python scripts/render.py")
    return 0


if __name__ == "__main__":
    sys.exit(main())
