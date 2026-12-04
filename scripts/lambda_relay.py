"""서울 리전 AWS Lambda 에 그대로 붙여넣는 한국 IP 릴레이.

왜 필요한가
    GitHub Actions 러너는 해외(미국) IP 라서 미래에셋(TIGER)과 삼성액티브(KoAct)가
    403 으로 막는다. 이 함수를 서울 리전(ap-northeast-2) 에 두고 Function URL 로만
    열어두면, Actions 가 한국 IP 를 빌려 대신 받아올 수 있다.

지켜야 할 것
    - pip 설치·Layer 없이 동작해야 한다. AWS 콘솔에서 코드만 붙여넣고
      런타임 Python 3.11 이상을 고르면 바로 실행되어야 하므로 표준 라이브러리만 쓴다.
    - 실패를 감추지 않는다. 403 이면 상태코드와 본문 앞부분을 그대로 돌려준다.
      (어느 단계에서 막혔는지 로그를 보고 바로 알 수 있어야 한다)

환경변수
    RELAY_TOKEN   설정하면 요청 헤더 x-relay-token 이 이 값과 같아야 응답한다.
                  Function URL 은 공개 주소이므로 반드시 설정할 것을 권한다.

요청 (POST, JSON)
    {"target": "ping"}
        배포 확인용. 토큰이 필요한지만 알려준다.
    {"target": "mirae", "ksd_fund": "KR7466950003", "date": "20261201"}
        TIGER. 상세페이지로 쿠키를 받은 뒤 ajax 로 구성종목 JSON 을 가져온다.
    {"target": "samsung", "fund_id": "2ETFL3", "date": "20261201"}
        KoAct. 엑셀 다운로드를 먼저 시도하고, 안 되면 JSON API 로 내려간다.

응답 (JSON)
    {"ok": true,  "status": 200, ...}
    {"ok": false, "status": 403, "error": "..."}   ← 어디서 막혔는지 진단용

AWS 콘솔의 '테스트' 탭에서는 event JSON 을 그대로 넣어도 된다
(Function URL 처럼 body 로 감싸지 않아도 되게 처리해 둔다).
"""

from __future__ import annotations

import base64
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from http.cookiejar import CookieJar

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
# 한 호출에서 최대 2번(상세페이지+ajax, 엑셀+JSON) 요청하므로, 함수 제한 시간
# 30초 안에 끝나도록 요청별 12초로 잡는다. 넘기면 실패로 보고 사유를 돌려준다.
TIMEOUT = 12

MIRAE_DETAIL = ("https://investments.miraeasset.com/tigeretf/ko/product/search/"
                "detail/index.do")
MIRAE_AJAX = ("https://investments.miraeasset.com/tigeretf/ko/product/chart/"
              "prdct-item-list.ajax")

SAMSUNG_XLS = "https://www.samsungactive.co.kr/excel_pdf.do"
SAMSUNG_API = "https://www.samsungactive.co.kr/api/v1/product/etf/{fid}.do"
SAMSUNG_VIEW = "https://www.samsungactive.co.kr/etf/view.do?id={fid}"

JSON_HEADERS = {
    "Content-Type": "application/json; charset=utf-8",
    "Cache-Control": "no-store",
}


# ──────────────────────────────────────────────────────────────
# 공통 도구
# ──────────────────────────────────────────────────────────────
def _token() -> str:
    return os.environ.get("RELAY_TOKEN", "").strip()


def _response(status: int, payload: dict) -> dict:
    return {
        "statusCode": status,
        "headers": dict(JSON_HEADERS),
        "body": json.dumps(payload, ensure_ascii=False),
    }


def _header(event: dict, name: str):
    """헤더 이름은 대소문자가 제각각이라 소문자로 비교한다."""
    for key, value in (event.get("headers") or {}).items():
        if str(key).lower() == name.lower():
            return value
    return None


def _preview(body: bytes, limit: int = 300) -> str:
    """차단 페이지·오류 본문을 한 줄로 짧게. 로그에 넣어 원인을 보려는 용도."""
    try:
        text = body.decode("utf-8", "replace")
    except Exception:
        return repr(body[:limit])
    text = " ".join(text.split())
    return text[:limit]


def _fetch(url: str, *, data: bytes | None = None, headers: dict | None = None,
           opener: urllib.request.OpenerDirector | None = None):
    """(상태코드, 본문, Content-Type) 을 돌려준다.

    HTTP 오류(403 등)도 예외로 터뜨리지 않고 상태코드로 받아, 차단 페이지 본문을
    그대로 진단에 쓸 수 있게 한다.
    """
    request = urllib.request.Request(
        url, data=data, headers=headers or {},
        method="POST" if data is not None else "GET",
    )
    op = opener or urllib.request.build_opener()
    try:
        with op.open(request, timeout=TIMEOUT) as resp:
            return resp.status, resp.read(), (resp.headers.get("Content-Type") or "")
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read()
        except Exception:
            body = b""
        ctype = exc.headers.get("Content-Type") if exc.headers else ""
        return exc.code, body, ctype or ""


# ──────────────────────────────────────────────────────────────
# 미래에셋 (TIGER)
# ──────────────────────────────────────────────────────────────
def _mirae(payload: dict) -> dict:
    ksd_fund = str(payload.get("ksd_fund") or "").strip()
    date = str(payload.get("date") or "").strip()
    if not ksd_fund:
        return {"ok": False, "status": 400, "error": "ksd_fund 가 필요합니다"}

    base_headers = {"User-Agent": UA, "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8"}
    detail_url = f"{MIRAE_DETAIL}?ksdFund={urllib.parse.quote(ksd_fund)}"

    # 1) 상세 페이지를 먼저 열어 세션 쿠키를 받는다.
    #    쿠키 없이 ajax 를 부르면 403 이 온다(브라우저도 페이지를 먼저 열기 때문).
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(CookieJar())
    )
    try:
        status, body, _ = _fetch(
            detail_url, opener=opener,
            headers={**base_headers, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"},
        )
    except Exception as exc:  # DNS·TLS·타임아웃 등
        return {"ok": False, "status": 0,
                "error": f"상세페이지 요청 실패 {type(exc).__name__}: {exc}"}
    if status != 200:
        return {"ok": False, "status": status,
                "error": f"상세페이지 HTTP {status}: {_preview(body)}"}

    # 2) 구성종목 ajax. 파라미터는 기존 수집기와 동일하게 쿼리스트링으로 보낸다.
    query = urllib.parse.urlencode({
        "ksdFund": ksd_fund, "prfPrd": "Week01",
        "fixDate": date, "listCnt": "300",
    })
    ajax_headers = {
        **base_headers,
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "X-Requested-With": "XMLHttpRequest",
        "Origin": "https://investments.miraeasset.com",
        "Referer": detail_url,
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
    }
    try:
        status, body, _ = _fetch(f"{MIRAE_AJAX}?{query}", data=b"",
                                 headers=ajax_headers, opener=opener)
    except Exception as exc:
        return {"ok": False, "status": 0,
                "error": f"ajax 요청 실패 {type(exc).__name__}: {exc}"}
    if status != 200:
        return {"ok": False, "status": status,
                "error": f"ajax HTTP {status}: {_preview(body)}"}
    try:
        data = json.loads(body.decode("utf-8", "replace"))
    except ValueError:
        return {"ok": False, "status": status,
                "error": f"ajax 응답이 JSON 아님: {_preview(body)}"}

    rows = data.get("rtnData") or []
    return {"ok": True, "status": 200, "count": len(rows), "data": data}


# ──────────────────────────────────────────────────────────────
# 삼성액티브 (KoAct)
# ──────────────────────────────────────────────────────────────
def _samsung(payload: dict) -> dict:
    fund_id = str(payload.get("fund_id") or "").strip()
    date = str(payload.get("date") or "").strip()
    if not fund_id:
        return {"ok": False, "status": 400, "error": "fund_id 가 필요합니다"}

    headers = {
        "User-Agent": UA,
        "Accept": "*/*",
        "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8",
        "Referer": SAMSUNG_VIEW.format(fid=urllib.parse.quote(fund_id)),
    }
    notes: list[str] = []

    # 1) 엑셀 다운로드. 과거 날짜까지 이 경로로 받을 수 있다.
    xls_query = urllib.parse.urlencode({"fId": fund_id, "gijunYMD": date})
    try:
        status, body, ctype = _fetch(f"{SAMSUNG_XLS}?{xls_query}", headers=headers)
    except Exception as exc:
        status, body, ctype = 0, b"", ""
        notes.append(f"엑셀 요청 예외 {type(exc).__name__}: {exc}")

    if status == 200 and body:
        # 진짜 엑셀인지 확인한다(xlsx=PK, xls=OLE). 200 이라도 차단·오류 HTML 이 온다.
        if body[:2] == b"PK" or body[:4] == b"\xd0\xcf\x11\xe0":
            return {"ok": True, "kind": "excel", "status": 200,
                    "bytes": len(body),
                    "content_b64": base64.b64encode(body).decode("ascii")}
        notes.append(f"엑셀 경로가 파일이 아님(Content-Type {ctype or '?'}): {_preview(body)}")
    elif status != 200:
        notes.append(f"엑셀 HTTP {status}: {_preview(body)}")

    # 2) 예비 경로: JSON API (오늘치 중심)
    api_headers = {**headers, "Accept": "application/json, text/plain, */*"}
    try:
        status2, body2, _ = _fetch(SAMSUNG_API.format(fid=urllib.parse.quote(fund_id)),
                                  headers=api_headers)
    except Exception as exc:
        notes.append(f"JSON 요청 예외 {type(exc).__name__}: {exc}")
        return {"ok": False, "status": 0, "error": " / ".join(notes)}

    if status2 != 200:
        notes.append(f"JSON HTTP {status2}: {_preview(body2)}")
        return {"ok": False, "status": status2, "error": " / ".join(notes)}
    try:
        data = json.loads(body2.decode("utf-8", "replace"))
    except ValueError:
        notes.append(f"JSON 경로도 JSON 아님: {_preview(body2)}")
        return {"ok": False, "status": status2, "error": " / ".join(notes)}

    return {"ok": True, "kind": "json", "status": 200, "data": data}


# ──────────────────────────────────────────────────────────────
# 핸들러
# ──────────────────────────────────────────────────────────────
def _is_function_url(event: dict) -> bool:
    """Function URL 로 들어온 요청인지. 콘솔 테스트 이벤트에는 없다."""
    return bool(event.get("requestContext") or event.get("version"))


def _authorized(event: dict) -> bool:
    token = _token()
    if not token:
        return True                       # 토큰 미설정 = 인증 없이 동작
    given = _header(event, "x-relay-token")
    if given is not None:
        return str(given) == token
    # 헤더가 아예 없는 직접 호출(콘솔 테스트)은 통과시키고,
    # Function URL 요청은 헤더가 항상 있으므로 여기 오면 거부한다.
    return not _is_function_url(event)


def _payload(event: dict) -> dict:
    """Function URL 봉투(body 문자열)와 콘솔 테스트 JSON 을 모두 받아준다."""
    body = event.get("body")
    if body is None:
        return dict(event)
    if event.get("isBase64Encoded"):
        body = base64.b64decode(body).decode("utf-8")
    if isinstance(body, (bytes, bytearray)):
        body = body.decode("utf-8")
    body = (body or "").strip()
    if not body:
        return {}
    data = json.loads(body)
    if not isinstance(data, dict):
        raise ValueError("요청 본문이 JSON 객체가 아닙니다")
    return data


def lambda_handler(event, context=None):
    event = event if isinstance(event, dict) else {}

    if not _authorized(event):
        return _response(401, {"ok": False, "status": 401,
                               "error": "릴레이 토큰(x-relay-token)이 맞지 않습니다"})

    try:
        payload = _payload(event)
    except Exception as exc:
        return _response(400, {"ok": False, "status": 400,
                               "error": f"요청 본문을 읽지 못했습니다: {exc}"})

    target = str(payload.get("target") or "").strip().lower()
    try:
        if target in ("", "ping", "health"):
            return _response(200, {"ok": True, "status": 200, "message": "pong",
                                   "token_required": bool(_token())})
        if target == "mirae":
            result = _mirae(payload)
        elif target == "samsung":
            result = _samsung(payload)
        else:
            return _response(400, {"ok": False, "status": 400,
                                   "error": f"알 수 없는 target: {target!r} "
                                            f"(mirae | samsung | ping)"})
    except Exception as exc:              # 예상 못 한 오류도 JSON 으로 돌려준다
        return _response(500, {"ok": False, "status": 500,
                               "error": f"{type(exc).__name__}: {exc}"})

    return _response(200 if result.get("ok") else (result.get("status") or 502), result)
