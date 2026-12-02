#!/bin/sh
# Runs every time the container starts: installs any new Python parts an update needs, then starts the ERP.
cd /app || exit 1
if [ ! -f wsgi.py ]; then
  echo "The ERP program files are not in the app folder yet. Copy the contents of the 'erp' folder from ERP-latest.zip into it."
  sleep 3600; exit 1
fi
NEW=$(md5sum requirements.txt | cut -d' ' -f1)
if [ "$NEW" != "$(cat /opt/req.md5 2>/dev/null)" ]; then
  pip install --no-cache-dir -r requirements.txt && echo "$NEW" > /opt/req.md5
fi
exec gunicorn -w ${ERP_WORKERS:-3} --threads ${ERP_THREADS:-8} --timeout 600 -b 0.0.0.0:8000 wsgi:app
