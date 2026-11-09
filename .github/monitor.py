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
            status, version, success, error = None, None, False, None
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
                if not success:
                    error = "unexpected analysis response"
            except (OSError, ValueError, KeyError, TypeError, AttributeError, http.client.HTTPException) as exc:
                error = f"{type(exc).__name__}: {exc}"
            finally:
                connection.close()
            row = dict(start=started, end=utcnow(), elapsed_ms=round((time.monotonic() - timer) * 1000),
                       status=status, analysis_ok=success, version=version, error=error)
            log.write(json.dumps(row, ensure_ascii=False) + "\n")
            if success and not (directory / "ready").exists():
                (directory / "ready").touch()
            time.sleep(1)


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
    begin, finish = markers.get("start"), markers.get("end")
    expected = markers.get("version")
    before = [row for row in rows if begin and row["end"] < begin]
    during = [row for row in rows if begin and row["end"] >= begin and (not finish or row["start"] < finish)]
    after = [row for row in rows if finish and row["start"] >= finish]
    successes = sum(row["analysis_ok"] for row in rows)
    versions = list(dict.fromkeys(row["version"] or "unreported" for row in rows if row["analysis_ok"]))
    timestamp = dt.datetime.fromisoformat
    gaps = [(timestamp(b["start"]) - timestamp(a["end"])).total_seconds() for a, b in zip(rows, rows[1:])]
    intervals = [(timestamp(b["start"]) - timestamp(a["start"])).total_seconds() for a, b in zip(rows, rows[1:])]
    post_seconds = (timestamp(after[-1]["end"]) - timestamp(finish)).total_seconds() if after else 0
    confirmed = bool(after and expected and any(row["analysis_ok"] and row["version"] == expected for row in after))
    complete = bool(before and during and after and post_seconds >= 30 and confirmed)
    assessment = ("Failures observed in sampled requests" if successes != len(rows)
                  else "No failures in sampled requests" if complete else "Incomplete verification window")
    out = [
        "### GreenDex deployment verification",
        "",
        f"- URL {probe.get('url', os.environ.get('MONITOR_URL', 'unavailable'))}",
        f"- UTC deployment **{begin or 'not started'} → {finish or 'unfinished'}**",
        f"- Deployment **{markers.get('outcome', 'unavailable')}** · {assessment}",
        f"- Requests **{successes} passed / {len(rows) - successes} failed** · post window **{post_seconds:.1f}s**",
        f"- Versions {' → '.join(versions) or 'unreported'}",
        f"- Actual request start intervals **{min(intervals, default=0):.2f}–{max(intervals, default=0):.2f}s** · maximum unverified gap **{max(gaps, default=0):.2f}s**",
        "- The time between recorded requests is unverified.",
        "",
        "| Phase | Start UTC | HTTP | Analysis | Latency | Response version |",
        "|---|---|---|---|---|---|",
    ]
    for name, samples in [("Before", before), ("During", during), ("After", after)]:
        row = next((sample for sample in samples if not sample["analysis_ok"]), samples[-1] if samples else None)
        if row:
            out.append(f"| {name} | {row['start']} | {row['status'] or '—'} | {'OK' if row['analysis_ok'] else 'FAIL'} | {row['elapsed_ms']} ms | {row['version'] or 'unreported'} |")
        else:
            out.append(f"| {name} | — | — | no observation | — | — |")
    report = "\n".join(out) + "\n"
    (directory / "summary.md").write_text(report, encoding="utf-8")
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as stream:
            stream.write(report)
    else:
        print(report)
    if markers.get("outcome") == "success" and not complete:
        raise SystemExit("Deployment verification did not cover all phases and the expected version")


if __name__ == "__main__":
    directory = Path(os.environ["MONITOR_DIR"])
    directory.mkdir(parents=True, exist_ok=True)
    if sys.argv[1:] == ["summary"]:
        summarize(directory)
    else:
        monitor(directory, os.environ["MONITOR_URL"])
        (directory / "finished").touch()
