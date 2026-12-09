"""Serve the account-bound study publication without loading the trading model."""
import hashlib
import json
import re
from datetime import UTC, datetime, timedelta
from html import escape
from html.parser import HTMLParser
from zoneinfo import ZoneInfo

from .production_runtime import BUILD_ID


MODES = {
    "waiting_open": "다음 정규장 대기", "observing": "개장 신호 관찰 중",
    "monitoring": "정규장 호가 관찰 중", "session_closed": "거래일 관찰 종료", "blocked": "자료 점검 필요",
}
LABELS = {
    "stale": "관찰 갱신 지연", "missing": "첫 관찰 보고서 대기", "blocked": "관찰 자료 점검 필요",
    "mismatch": "현재 계좌·버전의 보고서 대기", "invalid": "관찰 파일 확인 중",
}
REPORT_LIMIT = 16 * 1024 * 1024
MAX_AGE = timedelta(minutes=3)
KST = ZoneInfo("Asia/Seoul")
SANDBOX = ("sandbox; default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; "
           "form-action 'none'; frame-ancestors 'none'")


def _timestamp(raw):
    if not isinstance(raw, str):
        raise ValueError("missing time")
    value = datetime.fromisoformat(raw)
    if value.utcoffset() is None:
        raise ValueError("ambiguous time")
    return value.astimezone(UTC)


def _file(root, name):
    path = root / name
    if path.resolve() != root.parent.resolve() / root.name / name:
        raise ValueError("unexpected file")
    return path


def _read(root, name, maximum):
    with _file(root, name).open("rb") as source:
        data = source.read(maximum + 1)
    if not data or len(data) > maximum:
        raise ValueError("invalid publication size")
    return data


def publication(root, account, now):
    unavailable = {"status": "missing", "checked_at": None, "next_open_at": None,
                   "mode": None, "report_available": False}
    if root is None or not account:
        return unavailable, None
    try:
        index = json.loads(_read(root, "web-view.json", 4096))
        if not isinstance(index, dict) or type(index.get("schema")) is not int or index["schema"] != 1:
            raise ValueError("invalid index")
        if index["account_digest"] != account or index["build_id"] != BUILD_ID:
            return {**unavailable, "status": "mismatch"}, None
        checked = _timestamp(index["checked_at"])
        if checked > now or index["mode"] not in MODES:
            raise ValueError("invalid heartbeat")
        next_open = _timestamp(index["next_open_at"]) if index.get("next_open_at") is not None else None
        report = _read(root, "report.html", REPORT_LIMIT)
        status_file = _file(root, "status.json").stat()
        if (index.get("report_sha256") != hashlib.sha256(report).hexdigest() or
                index.get("status_revision") != [status_file.st_size, status_file.st_mtime_ns]):
            raise ValueError("incomplete publication")
        document = report.decode("utf-8")
        if not re.search(r"<body[\s>]", document[:65536], re.I) or "</body>" not in document.lower():
            raise ValueError("incomplete report")
        state = "blocked" if index["mode"] == "blocked" else "fresh"
        if now - checked > MAX_AGE or (index["mode"] == "waiting_open" and next_open and now >= next_open):
            state = "stale"
        return {"status": state, "mode": index["mode"], "checked_at": checked.isoformat(),
                "next_open_at": next_open.isoformat() if next_open and next_open > now and state == "fresh" else None,
                "report_available": True}, document
    except FileNotFoundError:
        return unavailable, None
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        return {**unavailable, "status": "invalid"}, None


class _ReportBody(HTMLParser):
    """Keep report tables, disclosures and text; navigation belongs to the dashboard."""
    tags = frozenset("main section header h1 h2 h3 p div span strong b small em details summary "
                     "table thead tbody tr th td caption pre br ul ol li".split())
    hidden = frozenset(("script", "style", "svg", "math", "iframe", "object", "template"))

    def __init__(self):
        super().__init__()
        self.body = False
        self.skipping = []
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag == "body":
            self.body = True
        elif self.body and tag in self.hidden:
            self.skipping.append(tag)
        elif self.body and not self.skipping and tag in self.tags:
            css = dict(attrs).get("class")
            attr = f' class="{css}"' if css in ("scroll", "muted", "status") else ""
            if tag == "th" and dict(attrs).get("scope") in ("row", "col"):
                attr += f' scope="{dict(attrs)["scope"]}"'
            self.parts.append(f"<{tag}{attr}>")

    def handle_endtag(self, tag):
        if self.skipping:
            if self.skipping[-1] == tag:
                self.skipping.pop()
        elif tag == "body":
            self.body = False
        elif self.body and tag in self.tags and tag != "br":
            self.parts.append(f"</{tag}>")

    def handle_data(self, data):
        if self.body and not self.skipping:
            self.parts.append(escape(data))


def page(view, document):
    title = "매매 관찰 보고서"
    label = MODES.get(view.get("mode"), "") if view["status"] == "fresh" else LABELS[view["status"]]
    note = label
    if view.get("checked_at"):
        checked = _timestamp(view["checked_at"]).astimezone(KST)
        note += f" · {checked:%Y-%m-%d %H:%M:%S} 한국시간 기준"
    if view["status"] == "stale":
        note += " · 이후 관찰은 확인되지 않았습니다."
    if document:
        note += " 최신 기록은 이 페이지를 새로고침해 확인하세요."
    parser = _ReportBody()
    if document:
        parser.feed(document)
        parser.close()
    content = "".join(parser.parts) if document else f"<main><h1>{title}</h1><p>새 관찰 기록을 확인한 후 다시 열어 주세요.</p></main>"
    return f"""<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{title}</title>
<style>*{{box-sizing:border-box}}body{{margin:0;color:#203830;background:#f5f7f4;font:16px/1.6 system-ui,sans-serif}}
main,aside{{max-width:960px;margin:auto;padding:16px 24px}}aside{{background:#e3eee8}}h1,h2{{line-height:1.3}}
.scroll,pre{{overflow:auto}}table{{border-collapse:collapse;min-width:100%;background:white}}th,td{{padding:8px 12px;border:1px solid #d5e0d9}}
th{{text-align:left}}td{{text-align:right}}summary{{cursor:pointer}}pre{{white-space:pre-wrap;overflow-wrap:anywhere}}
@media(max-width:600px){{main,aside{{padding:12px}}table{{font-size:14px}}}}</style></head>
<body><aside>{escape(note)}</aside>{content}</body></html>"""
