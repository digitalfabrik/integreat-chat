import argparse
import json
import mimetypes
import uuid
from datetime import UTC, datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

BASE = Path(__file__).resolve().parent
URL = "http://127.0.0.1:8000/bescheidcheck/analyze/en/"


def read_sse(response):
    event = None
    data_lines = []

    for raw_line in response:
        line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")

        if not line:
            if data_lines:
                yield event, json.loads("\n".join(data_lines))
            event = None
            data_lines = []
        elif line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip())

    if data_lines:
        yield event, json.loads("\n".join(data_lines))


def submit(document, region):
    expected_path = BASE / "expected" / f"{document}.json"
    expected = json.loads(expected_path.read_text(encoding="utf-8"))

    file_path = BASE / "documents" / expected["filename"]

    if not file_path.is_file():
        raise FileNotFoundError(file_path)

    boundary = uuid.uuid4().hex
    filename = file_path.name

    body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="region"\r\n\r\n'
        f"{region}\r\n"
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="files"; filename="{filename}"\r\n'
        f"Content-Type: {mimetypes.guess_type(filename)[0] or 'application/octet-stream'}\r\n\r\n"
    ).encode()

    body += file_path.read_bytes()
    body += f"\r\n--{boundary}--\r\n".encode()

    request = Request(
        URL,
        data=body,
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Accept": "text/event-stream",
        },
        method="POST",
    )

    print("Document:", filename)
    print("Region:", region)
    print("Sending to local Bescheid-Check...")

    result = None

    try:
        with urlopen(request, timeout=300) as response:
            for event, data in read_sse(response):
                if event == "stage":
                    print(
                        "Stage:",
                        data.get("stage"),
                        data.get("status"),
                    )

                elif event == "error":
                    raise RuntimeError(
                        "Bescheid-Check pipeline returned an error. "
                        "Check local server logs."
                    )

                elif event == "result":
                    result = data
                    break

    except HTTPError as exc:
        raise RuntimeError(
            f"HTTP {exc.code}. Check the region and server logs."
        ) from exc

    except URLError as exc:
        raise RuntimeError(
            "Cannot connect to local Bescheid-Check. "
            "Check that the Django server is running."
        ) from exc

    if not isinstance(result, dict):
        raise RuntimeError("No result event received")  # noqa: TRY004 - callers handle this error class

    if not isinstance(result.get("classification"), dict):
        raise RuntimeError("Missing classification")  # noqa: TRY004 - callers handle this error class

    if not isinstance(result.get("extracted_data"), dict):
        raise RuntimeError("Missing extracted_data")  # noqa: TRY004 - callers handle this error class

    output = {
        "document_id": expected["document_id"],
        "classification": result["classification"],
        "extracted_data": result["extracted_data"],
    }

    output_dir = BASE / "responses" / "automated"
    output_dir.mkdir(parents=True, exist_ok=True)

    timestamp = datetime.now(UTC).strftime(
        "%Y%m%dT%H%M%S%fZ"
    )

    output_path = output_dir / f"{document}_{timestamp}.json"

    with output_path.open("x", encoding="utf-8") as file:
        json.dump(output, file, ensure_ascii=False, indent=2)

    expected_type = expected["classification"]["type"]
    actual_type = output["classification"]["type"]

    print("\nRESULT")
    print("Classification:", actual_type)
    print("Classification correct:", expected_type == actual_type)
    print("Extraction fields:", len(output["extracted_data"]))

    previous_path = BASE / "responses" / f"{document}.json"

    if previous_path.exists():
        previous = json.loads(
            previous_path.read_text(encoding="utf-8")
        )

        old_fields = previous.get("extracted_data", {})
        new_fields = output["extracted_data"]

        changed = sorted(
            key
            for key in set(old_fields) | set(new_fields)
            if old_fields.get(key) != new_fields.get(key)
        )

        print("Changed extraction fields:", changed or "none")

    print("Saved:", output_path)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--document",
        default="dublin_001",
    )

    parser.add_argument(
        "--region",
        required=True,
    )

    args = parser.parse_args()

    if Path(args.document).name != args.document:
        parser.error("Invalid document identifier")

    submit(args.document, args.region)
