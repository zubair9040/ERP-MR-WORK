#!/bin/sh
# Runs every time the container starts: installs any new Python parts an update needs, then starts the ERP.
# The parts are also kept in the data folder (python_parts), so the ERP starts even when there is no internet.
cd "${ERP_APP_DIR:-/app}" || exit 1
if [ ! -f wsgi.py ]; then
  echo "The ERP program files are not in the app folder yet. Copy the contents of the 'erp' folder from ERP-latest.zip into it."
  sleep 3600; exit 1
fi
MARK="${ERP_REQ_MARK:-/opt/req.md5}"
PARTS="${ERP_DATA_DIR:-/data}/python_parts"
NEW=$(md5sum requirements.txt | cut -d' ' -f1)
if [ "$NEW" != "$(cat "$MARK" 2>/dev/null)" ]; then
  if [ "$NEW" = "$(cat "$PARTS/ready.md5" 2>/dev/null)" ] && pip install --no-cache-dir --no-index --find-links "$PARTS" -r requirements.txt; then
    echo "$NEW" > "$MARK"
  elif pip install --no-cache-dir -r requirements.txt; then
    echo "$NEW" > "$MARK"
  elif python -c "import flask, reportlab, requests, openpyxl, pypdf, pymupdf, gunicorn" 2>/dev/null; then
    echo "No internet for the new Python parts: starting with the ones already here. They are tried again at the next start."
  else
    echo "The Python parts are not here and could not be downloaded. Connect the server to the internet once; it tries again in a minute."
    sleep 60; exit 1
  fi
fi
# keep a copy of the parts on the NAS disk, in the background (needs internet once; a failure changes nothing and is tried at the next start)
if [ "$NEW" != "$(cat "$PARTS/ready.md5" 2>/dev/null)" ]; then
  (
    rm -rf "$PARTS.new"
    if mkdir -p "$PARTS.new" && pip download -q --disable-pip-version-check --no-cache-dir -d "$PARTS.new" -r requirements.txt >/dev/null 2>&1; then
      echo "$NEW" > "$PARTS.new/ready.md5"
      rm -rf "$PARTS" && mv "$PARTS.new" "$PARTS" && echo "The Python parts are saved: the ERP can now start without internet."
    else
      rm -rf "$PARTS.new"
    fi
    exit 0
  ) &
fi
exec gunicorn -w ${ERP_WORKERS:-3} --threads ${ERP_THREADS:-8} --timeout 600 -b 0.0.0.0:${ERP_PORT:-8000} wsgi:app
