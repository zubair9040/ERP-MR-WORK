# Running the ERP on your Synology DS923+

Two folders on the NAS, kept apart:
- **app**: the program files. Replaced by "Update system" inside the ERP.
- **data**: your database, daily backups, pictures. **Never replaced.**

## One-time setup (about 30 minutes)

1. **DSM → Package Center** → install **Container Manager**.
2. **File Station** → in the shared folder `docker` (create it in Control Panel → Shared Folder if it doesn't exist) make these folders:
   `docker/erp/app`   `docker/erp/data`   `docker/erp/build`
3. On your laptop, extract **ERP-latest.zip**. Open the extracted `erp` folder and:
   - copy **everything inside it** (wsgi.py, manage.py, requirements.txt, the `erp` folder, ...) into `docker/erp/app`
   - copy the 3 files from its `nas` folder (**Dockerfile, start.sh, docker-compose.yml**) into `docker/erp/build`
4. If you already work on your laptop and want to keep that data, copy the contents of your old `data` folder into `docker/erp/data` **before** starting.
5. **Container Manager → Project → Create**: name `erp`, path `/docker/erp/build`, choose "Use existing docker-compose.yml", then **Build / Start**. The first start downloads Python parts and takes a few minutes.
6. Open `http://NAS-IP-ADDRESS:8000` in Chrome from any PC in the office (NAS IP is in DSM → Control Panel → Network). On a new system, create the admin login.
7. In your router, give the NAS a fixed (reserved) IP address so the link never changes. Bookmark the address on every PC.

If your volume is not `volume1`, or port 8000 is already used, change those two things in `docker-compose.yml` (the `/volume1/...` paths, or the left number in `"8000:8000"`).

## Updating (no files to replace)

1. You receive a new **ERP-latest.zip**.
2. In the ERP: left menu → **Update system** → choose the zip → **Upload and update**.
3. It backs up the database, keeps a copy of the old program, installs the new files and restarts by itself (about 20 seconds). Press **Ctrl+F5**.

Your data is not touched by an update. Old program copies are kept in `docker/erp/data/code_backups` (last 5) if you ever need to go back.

## Backups (important)

- The ERP already makes a database backup every day in `docker/erp/data/backups` (kept 30 days).
- Also set **Hyper Backup** (DSM) to copy the folder `docker/erp` to a USB drive or a cloud account every night. A NAS disk failure or fire must not take your books with it.

## Any router, and no internet

The ERP runs on the NAS. The PCs and the NAS only need the **same router (switched on)**; the internet can be off.

1. **Use the server's name, not its number.** Another router gives the NAS another number, the name stays. The name is in DSM -> Control Panel -> Network -> General -> Server Name (the same name as in the Excel path `\\SERVERNAME\...`). Open `http://SERVERNAME:8000`. On phones try `http://SERVERNAME.local:8000`.
2. **Firewall (only if it is on):** DSM -> Control Panel -> Security -> Firewall -> Edit Rules -> Create: ports Custom, Destination port, TCP, `8000,442`; source Specific IP -> Subnet `192.168.0.0`, mask `255.255.0.0`; action Allow; above any Deny rule. This covers every router whose addresses start with 192.168.
3. **Start without internet:** the ERP keeps its Python parts in `docker/erp/data/python_parts` (about 120 MB). They are saved at the first start with internet; after that it can start without it, also when the container is made new.

Without internet only WhatsApp, email and courier tracking do not work: the bill is saved and the ERP says it was not sent.

## Phones and outside the office

- In the office: phones on the same Wi-Fi can open the same `http://NAS-IP:8000` link.
- From outside, without buying a VPS or domain: install the free **Tailscale** package on the NAS and the Tailscale app on the phone or laptop. It gives a private link to the NAS only for your own devices.
- Note: "Add to home screen" as an app needs a secure (https) address; the plain office link works as a normal web page.


## How many people can use it?

The ERP runs 3 programs x 8 threads (24 people at the same moment). Tested with 100 simulated staff on a database of 32,000 invoices: no errors, normal pages open in under half a second, the dashboard about a third of a second (up to 2 seconds in the busiest moments).
To change it, add `ERP_WORKERS` and `ERP_THREADS` to the environment in docker-compose.yml (for example `ERP_WORKERS=4`) and restart the container.
Heavy jobs (a big Excel export, a backup, printing 100+ bills) take a few seconds: do them outside the busiest hour.
