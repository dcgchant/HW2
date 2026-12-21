"""Sample the real analysis endpoint and report observed deployment continuity."""
import datetime as dt
import hashlib
import http.client
import json
import os
from pathlib import Path
import struct
import sys
import time
import zlib
from urllib.parse import urlsplit


def utcnow():
    return dt.datetime.now(dt.UTC).isoformat(timespec="milliseconds")


def chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def probe_image():
    # Fixed synthetic fixture, independent of the evaluation dataset.
    rows = []
    for y in range(48):
        row = bytearray([0])
        for x in range(48):
            inside = (x - 24) ** 2 + 2 * (y - 24) ** 2 < 410
            row.extend((44, 125, 62) if inside else (239, 234, 216))
        rows.append(row)
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", 48, 48, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(rows)))
            + chunk(b"IEND", b""))


def monitor(directory, url):
    target = urlsplit(url)
    image = probe_image()
    boundary = "greendex-fixed-probe"
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="probe.png"\r\n'
            "Content-Type: image/png\r\n\r\n").encode() + image + f"\r\n--{boundary}--\r\n".encode()
    headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    metadata = {"url": url, "probe_sha256": hashlib.sha256(image).hexdigest(), "started": utcnow()}
    (directory / "probe.json").write_text(json.dumps(metadata), encoding="utf-8")
    with (directory / "requests.jsonl").open("w", encoding="utf-8", buffering=1) as log:
        while not (directory / "stop").exists():
            connection = http.client.HTTPConnection(target.hostname, target.port, timeout=5)
            started = utcnow()
            timer = time.monotonic()
            status, version, success, error, top1 = None, None, False, None, None
            try:
                connection.request("POST", target.path, body, headers)
                response = connection.getresponse()
                status = response.status
                version = response.getheader("X-Deployment-Version")
                data = json.loads(response.read())
                candidates = data.get("predictions")
                success = (status == 200 and isinstance(candidates, list) and len(candidates) == 3
                           and all(item.get("label") and 0 <= item["score"] <= 1 for item in candidates)
                           and data.get("image_size") == [48, 48])
                if success:
                    top1 = candidates[0].get("name_ko") or candidates[0]["label"]
                else:
                    error = "unexpected analysis response"
            except (OSError, ValueError, KeyError, TypeError, AttributeError, http.client.HTTPException) as exc:
                error = f"{type(exc).__name__}: {exc}"
            finally:
                connection.close()
            row = dict(start=started, end=utcnow(), elapsed_ms=round((time.monotonic() - timer) * 1000),
                       status=status, analysis_ok=success, top1=top1, version=version, error=error)
            log.write(json.dumps(row, ensure_ascii=False) + "\n")
            if success and not (directory / "ready").exists():
                (directory / "ready").touch()
            time.sleep(1)


def short_version(value):
    if not value:
        return "헤더 없음"
    return value[:10] if len(value) == 40 else value


def summarize(directory):
    def read_json(name):
        path = directory / name
        return json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}

    probe = read_json("probe.json")
    markers = read_json("deployment.json")
    log = directory / "requests.jsonl"
    lines = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    rows = [json.loads(line) for line in lines if line.strip()]
    for line in lines:
        print(line)
    def timestamp(value):
        return dt.datetime.fromisoformat(value).astimezone(dt.UTC) if value else None

    begin, finish = timestamp(markers.get("start")), timestamp(markers.get("end"))
    expected = markers.get("version")
    before, during, after = [], [], []
    for row in rows:
        row["start"], row["end"] = timestamp(row["start"]), timestamp(row["end"])
        if not begin or row["end"] < begin:
            before.append(row)
        elif finish and row["start"] >= finish:
            after.append(row)
        else:
            during.append(row)
    successes = sum(row["analysis_ok"] for row in rows)
    gaps = [(b["start"] - a["end"]).total_seconds() for a, b in zip(rows, rows[1:])]
    intervals = [(b["start"] - a["start"]).total_seconds() for a, b in zip(rows, rows[1:])]
    post_seconds = (after[-1]["end"] - finish).total_seconds() if after else 0
    confirmed = bool(after and expected and all(row["version"] == expected for row in after))
    failures = []
    if markers.get("outcome") != "success":
        failures.append("배포 미완료")
    if not (before and during and after and begin < finish and post_seconds >= 30):
        failures.append("관측 구간 부족")
    if successes != len(rows):
        failures.append("분석 요청 실패")
    if not confirmed:
        failures.append("배포 후 버전 불일치 또는 누락")

    previous = before[-1]["version"] if before else None
    if not confirmed:
        change = f"목표 {short_version(expected)} 확인 실패"
    elif not previous:
        change = f"배포 전 버전 미확인 · 배포 후 {short_version(expected)}"
    elif previous == expected:
        change = f"동일 버전 재배포 {short_version(expected)}"
    else:
        change = f"버전 전환 {short_version(previous)} → {short_version(expected)}"
    window = " → ".join(t.strftime("%Y-%m-%d %H:%M:%S") if t else "—" for t in (begin, finish))
    spacing = (f"{min(intervals):.2f}–{max(intervals):.2f}초 · 최대 기록 공백 {max(gaps):.2f}초"
               if intervals else "측정 불가")
    out = [
        "### 초록도감 배포 검증 · " + (" / ".join(failures) or "관측 요청 모두 성공"),
        "",
        f"- POST {probe.get('url', os.environ.get('MONITOR_URL', '—'))} · **{change}**",
        f"- 배포 시간(UTC) {window} · 종료 후 {post_seconds:.1f}초 관측",
        f"- 총 **{len(rows)}건** · 성공 **{successes}건** · 실패 **{len(rows) - successes}건**",
        "",
        "| 구간 | 성공/전체 | 대표 요청(UTC) | HTTP | 분석 | 응답 시간 | 1순위 후보 | 응답 버전 |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for name, samples in [("배포 전", before), ("배포 중", during), ("배포 후", after)]:
        if not samples:
            out.append(f"| {name} | 0/0 | — | — | — | — | — | — |")
            continue
        passed = sum(sample["analysis_ok"] for sample in samples)
        row = next((s for s in samples if not s["analysis_ok"]
                    or (samples is after and s["version"] != expected)), samples[-1])
        out.append(f"| {name} | {passed}/{len(samples)} | {row['start'].time().isoformat(timespec='milliseconds')} "
                   f"| {row['status'] or '—'} | {'OK' if row['analysis_ok'] else 'FAIL'} "
                   f"| {row['elapsed_ms']} ms | {row.get('top1') or '—'} | {short_version(row['version'])} |")
    out.extend(["", f"요청 시작 간격 {spacing}. 각 응답이 끝난 뒤 다음 요청까지의 구간은 검증하지 않았습니다."])
    report = "\n".join(out) + "\n"
    (directory / "summary.md").write_text(report, encoding="utf-8")
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as stream:
            stream.write(report)
    else:
        print(report)
    if failures:
        raise SystemExit(" / ".join(failures))


if __name__ == "__main__":
    directory = Path(os.environ["MONITOR_DIR"])
    directory.mkdir(parents=True, exist_ok=True)
    if sys.argv[1:] == ["summary"]:
        summarize(directory)
    else:
        monitor(directory, os.environ["MONITOR_URL"])
        (directory / "finished").touch()
