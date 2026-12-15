# syntax=docker/dockerfile:1

FROM python:3.11-slim-bookworm

# ============================================================
# DiskwalaV1 - Browser Recovery V17
# ============================================================

LABEL maintainer="400NoobDeveloper"
LABEL application="DiskwalaV1"
LABEL browser-recovery="V17"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_DEFAULT_TIMEOUT=180 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    PLAYWRIGHT_DOWNLOAD_CONNECTION_TIMEOUT=180000 \
    PORT=10000 \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    TZ=Asia/Kolkata

# ============================================================
# Resolver settings
# ============================================================

ENV DW_BROWSER_WAIT=45 \
    DW_RESOLVE_TIMEOUT=120 \
    DW_DATABASE_TIMEOUT=15 \
    DW_QUEUE_TIMEOUT=180 \
    DW_DOWNLOAD_CONNECTIONS=16 \
    DW_CONNECT_TIMEOUT=20 \
    DW_READ_TIMEOUT=60 \
    DW_DOWNLOAD_RETRIES=3 \
    DW_REFRESH_ATTEMPTS=3 \
    DW_PROGRESS_INTERVAL=5 \
    DW_FIRST_BYTE_TIMEOUT=90

WORKDIR /app

# ============================================================
# System dependencies
# ============================================================

RUN apt-get update && \
    DEBIAN_FRONTEND=noninteractive \
    apt-get install -y --no-install-recommends \
    build-essential \
    gcc \
    g++ \
    make \
    libc6-dev \
    libffi-dev \
    libssl-dev \
    libjpeg62-turbo \
    libjpeg62-turbo-dev \
    zlib1g \
    zlib1g-dev \
    ffmpeg \
    mediainfo \
    libmediainfo0v5 \
    ca-certificates \
    curl \
    wget \
    fonts-liberation \
    fonts-dejavu-core \
    tzdata \
    tini \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# ============================================================
# Python requirements
# ============================================================

COPY requirements.txt /app/requirements.txt

RUN python -m pip install \
    --upgrade \
    --no-cache-dir \
    pip setuptools wheel

RUN python -m pip install \
    --no-cache-dir \
    --retries 5 \
    --timeout 180 \
    -r /app/requirements.txt

RUN python -m pip check

# ============================================================
# Install Playwright Chromium
# ============================================================

RUN python -m playwright install --with-deps chromium \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# ============================================================
# Verify Python imports
# ============================================================

RUN python - <<'PYTHON'
import asyncio
import importlib

loop = asyncio.new_event_loop()
asyncio.set_event_loop(loop)

modules = [
    "aiohttp",
    "aiofiles",
    "pyrogram",
    "tgcrypto",
    "motor",
    "pymongo",
    "playwright",
    "PIL",
    "hachoir",
    "pymediainfo",
    "dotenv",
    "dns",
]

try:
    for module in modules:
        importlib.import_module(module)
        print(f"[OK] {module}")

    from playwright.async_api import async_playwright

    print("[OK] Python imports verified")

finally:
    loop.close()
PYTHON

# ============================================================
# Verify media utilities
# ============================================================

RUN ffmpeg -version > /dev/null && \
    ffprobe -version > /dev/null && \
    mediainfo --Version && \
    echo "[OK] Media utilities verified"

# ============================================================
# Offline Chromium verification
# ============================================================

RUN python - <<'PYTHON'
import asyncio

from playwright.async_api import async_playwright


async def test_browser():

    async with async_playwright() as playwright:

        browser = await playwright.chromium.launch(
            headless=True,
            args=[
                "--disable-dev-shm-usage",
                "--disable-gpu",
            ],
        )

        try:

            page = await browser.new_page()

            await page.set_content(
                """
                <html>
                    <head>
                        <title>DiskwalaV1 V17</title>
                    </head>

                    <body>

                        <button id="download">
                            Download via Browser
                        </button>

                        <div id="result"></div>

                        <script>

                        document.getElementById(
                            "download"
                        ).onclick = function() {

                            document.getElementById(
                                "result"
                            ).textContent = "SUCCESS";

                        };

                        </script>

                    </body>

                </html>
                """
            )

            await page.locator(
                "#download"
            ).click(timeout=10000)

            result = await page.locator(
                "#result"
            ).inner_text()

            if result != "SUCCESS":
                raise RuntimeError(
                    "Browser interaction failed"
                )

            print("[OK] Chromium rendering verified")
            print("[OK] Browser interaction verified")

        finally:

            await browser.close()


asyncio.run(test_browser())
PYTHON

# ============================================================
# Copy repository
# ============================================================

COPY . /app/

RUN mkdir -p \
    /app/downloads \
    /app/temp \
    /app/logs

# ============================================================
# Verify required files
# ============================================================

RUN set -eu; \
    for file in \
        /app/bot.py \
        /app/requirements.txt \
        /app/scripts/fix_r15.py \
        /app/scripts/fix_r16.py \
        /app/scripts/fix_r17.py \
        /app/core/client.py \
        /app/handlers/resolver.py \
        /app/handlers/diskwala.py \
        /app/handlers/terabox.py \
        /app/handlers/download.py \
        /app/handlers/uploader.py \
        /app/handlers/toolkits.py; \
    do \
        if [ ! -s "$file" ]; then \
            echo "[ERROR] Missing: $file"; \
            exit 1; \
        fi; \
        echo "[OK] Found: $file"; \
    done

# ============================================================
# Verify original Python syntax
# ============================================================

RUN python -m compileall -q \
    /app/bot.py \
    /app/core \
    /app/handlers \
    /app/scripts/fix_r15.py \
    /app/scripts/fix_r16.py \
    /app/scripts/fix_r17.py

# ============================================================
# STEP 1: V15 installation
# ============================================================

RUN echo "INSTALLING BROWSER RECOVERY V15" && \
    python -u /app/scripts/fix_r15.py

RUN grep -Fq \
    "DISKWALA_BROWSER_RECOVERY_V15" \
    /app/handlers/diskwala.py && \
    echo "[OK] V15 installed"

# ============================================================
# STEP 2: V16 installation with compatibility correction
# ============================================================

RUN python -u - <<'PYTHON'
import ast
import sys

from textwrap import dedent, indent

sys.path.insert(0, "/app/scripts")

import fix_r16


print("=" * 60)
print("INSTALLING BROWSER RECOVERY V16")
print("=" * 60)


original_insert_after = fix_r16.insert_after


def corrected_insert_after(source, marker, block):

    metadata_marker = (
        "nodes = list(_file_nodes(payload))"
    )

    if marker != metadata_marker:

        return original_insert_after(
            source,
            marker,
            block,
        )

    tree = ast.parse(source)

    functions = [
        node
        for node in ast.walk(tree)
        if isinstance(
            node,
            (
                ast.FunctionDef,
                ast.AsyncFunctionDef,
            ),
        )
        and node.name == "process_response"
    ]

    if len(functions) != 1:

        raise RuntimeError(
            "Cannot identify process_response"
        )

    function = functions[0]

    matches = []

    expected = ast.dump(
        ast.parse(metadata_marker)
    )

    for node in ast.walk(function):

        if not isinstance(node, ast.Assign):
            continue

        statement = ast.get_source_segment(
            source,
            node,
        )

        if not statement:
            continue

        try:

            actual = ast.dump(
                ast.parse(statement.strip())
            )

        except SyntaxError:
            continue

        if actual == expected:
            matches.append(node)

    if len(matches) != 1:

        raise RuntimeError(
            "Cannot uniquely locate metadata capture"
        )

    node = matches[0]

    lines = source.splitlines(
        keepends=True
    )

    formatted = indent(
        dedent(block).strip("\n"),
        " " * node.col_offset,
    )

    lines.insert(
        node.end_lineno,
        "\n" + formatted + "\n",
    )

    updated = "".join(lines)

    ast.parse(updated)

    print("[OK] V16 insertion point corrected")

    return updated


fix_r16.insert_after = corrected_insert_after

fix_r16.install()

print("[OK] V16 installation finished")
PYTHON

RUN grep -Fq \
    "DISKWALA_BROWSER_RECOVERY_V16" \
    /app/handlers/diskwala.py && \
    echo "[OK] V16 installed"

# ============================================================
# STEP 3: V17 installation
# ============================================================

RUN echo "==================================================" && \
    echo "INSTALLING BROWSER RECOVERY V17" && \
    echo "==================================================" && \
    python -u /app/scripts/fix_r17.py

# ============================================================
# Verify V17 repeated execution
# ============================================================

RUN python -u /app/scripts/fix_r17.py

# ============================================================
# Verify final resolver syntax
# ============================================================

RUN python -m py_compile \
    /app/handlers/diskwala.py \
    /app/scripts/fix_r15.py \
    /app/scripts/fix_r16.py \
    /app/scripts/fix_r17.py

# ============================================================
# Verify all recovery layers
# ============================================================

RUN set -eu; \
    RESOLVER="/app/handlers/diskwala.py"; \
    for marker in \
        "DISKWALA_BROWSER_RECOVERY_V15" \
        "DISKWALA_BROWSER_RECOVERY_V16" \
        "DISKWALA_BROWSER_RECOVERY_V17" \
        "V15 BROWSER RECOVERY ACTIVE" \
        "V16 BROWSER RECOVERY ACTIVE" \
        "V17 BROWSER RECOVERY ACTIVE" \
        "V15 NETWORK RESPONSE" \
        "V15 DOWNLOAD EVENT" \
        "V16 FILE METADATA SAVED" \
        "V16 CONTROL SCAN" \
        "V16 CLICK SUCCESS" \
        "V16 CLICK FAILED" \
        "V16 DOWNLOAD URL ACCEPTED" \
        "V16 FIRST PARTY HTTP ERROR" \
        "V16 FINAL SUMMARY" \
        "V17 CONTROL" \
        "V17 MATCH SUMMARY"; \
    do \
        if ! grep -Fq "$marker" "$RESOLVER"; then \
            echo "[ERROR] Missing marker: $marker"; \
            exit 1; \
        fi; \
        echo "[OK] $marker"; \
    done

# ============================================================
# Final compatibility checks
# ============================================================

RUN python - <<'PYTHON'
import ast

from pathlib import Path

path = Path(
    "/app/handlers/diskwala.py"
)

source = path.read_text(
    encoding="utf-8"
)

tree = ast.parse(source)

compile(
    source,
    str(path),
    "exec",
)

functions = {
    node.name
    for node in ast.walk(tree)
    if isinstance(
        node,
        (
            ast.FunctionDef,
            ast.AsyncFunctionDef,
        ),
    )
}

required = {
    "_build_item",
    "_find_url",
    "_find_size",
    "_file_nodes",
    "_file_candidates",
    "_valid_file_url",
    "_normalize_payload",
    "_decode_json",
    "_host_matches",
    "resolve",
    "refresh_url",
    "resolve_with_browser",
    "process_response",
    "has_result",
    "v15_click_download",
    "v15_download_received",
    "v15_response_received",
    "v16_allowed_url",
    "v16_store_candidate",
    "v16_http_diagnostic",
    "_v17_normalize",
    "_v17_clean_label",
    "_v17_classify_control",
    "_v17_safe_label_summary",
}

missing = required - functions

if missing:

    raise RuntimeError(
        "Missing resolver functions: "
        + ", ".join(sorted(missing))
    )

for version in ("V15", "V16", "V17"):

    marker = (
        "# DISKWALA_BROWSER_RECOVERY_"
        + version
    )

    count = source.count(marker)

    if count != 1:

        raise RuntimeError(
            f"Invalid {version} installation count: "
            f"{count}"
        )

    print(
        f"[OK] {version} installed exactly once"
    )


def get_function(name):

    nodes = [
        node
        for node in ast.walk(tree)
        if isinstance(
            node,
            (
                ast.FunctionDef,
                ast.AsyncFunctionDef,
            ),
        )
        and node.name == name
    ]

    if len(nodes) != 1:

        raise RuntimeError(
            f"Invalid function count: {name}"
        )

    return ast.get_source_segment(
        source,
        nodes[0],
    )


click_handler = get_function(
    "v15_click_download"
)

response_handler = get_function(
    "process_response"
)

download_handler = get_function(
    "v15_download_received"
)

find_size = get_function(
    "_find_size"
)

if "_v17_classify_control" not in click_handler:

    raise RuntimeError(
        "V17 matcher not connected"
    )

if "v16_file_info.update" not in response_handler:

    raise RuntimeError(
        "V16 metadata capture missing"
    )

if "v16_store_candidate" not in download_handler:

    raise RuntimeError(
        "Download event recovery missing"
    )

if "v16_file_info" in find_size:

    raise RuntimeError(
        "Metadata inserted into wrong function"
    )

print("[OK] V17 matcher connected")
print("[OK] Metadata capture verified")
print("[OK] Download event recovery verified")
print("[OK] Resolver compatibility verified")
PYTHON

# ============================================================
# Final application compilation
# ============================================================

RUN python -m compileall -q -f \
    /app/bot.py \
    /app/core \
    /app/handlers

# ============================================================
# Cleanup temporary files
# ============================================================

RUN rm -f \
    /app/handlers/diskwala.py.before-v15 \
    /app/handlers/diskwala.py.before-v16 \
    /app/handlers/diskwala.py.before-v17 \
    /app/handlers/diskwala.py.v13.bak \
    /app/handlers/resolver.py.before-v15 \
    /app/handlers/resolver.py.before-v16 \
    /app/handlers/resolver.py.before-v17 \
    /app/handlers/resolver.py.v13.bak \
    && find /app -type d \
       -name "__pycache__" \
       -prune -exec rm -rf '{}' +

# ============================================================
# Final build summary
# ============================================================

RUN echo "==================================================" && \
    echo "DISKWALAV1 V17 BUILD COMPLETE" && \
    echo "==================================================" && \
    echo "[OK] Python dependencies verified" && \
    echo "[OK] Chromium available" && \
    echo "[OK] Playwright verified" && \
    echo "[OK] FFmpeg available" && \
    echo "[OK] FFprobe available" && \
    echo "[OK] MediaInfo available" && \
    echo "[OK] V15 recovery installed" && \
    echo "[OK] V16 recovery installed" && \
    echo "[OK] V17 recovery installed" && \
    echo "[OK] Flexible button matcher installed" && \
    echo "[OK] Control diagnostics installed" && \
    echo "[OK] Metadata preservation enabled" && \
    echo "[OK] Download event recovery enabled" && \
    echo "[OK] Offline label tests passed" && \
    echo "[OK] Resolver syntax verified" && \
    echo "==================================================" && \
    echo "READY FOR RENDER DEPLOYMENT" && \
    echo "=================================================="

# ============================================================
# Render port
# ============================================================

EXPOSE 10000

# ============================================================
# Process management
# ============================================================

ENTRYPOINT ["/usr/bin/tini", "--"]

# ============================================================
# Start Telegram bot
# ============================================================

CMD ["python", "-u", "/app/bot.py"]
