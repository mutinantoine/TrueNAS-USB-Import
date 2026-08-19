# USB Import

A small web app for TrueNAS SCALE that imports photos and video from any
USB-attached card or drive — front-panel port, SD card reader, external
SSD — straight into a pool. No laptop in the middle, no login, checksum
verification on request, and safe-eject built in.

## Features

- Detects any USB-attached drive and lists it with live free/used space
- Mounts it **read-only** — nothing on the source can ever be modified
- Simple in-browser file browser: sort, select, nested folders
- Copies into a destination you configure, with conflict handling
  (skip / keep both / replace) if names collide
- Optional checksum verification after copying, to catch corruption that
  a plain size-and-date check would miss
- Stop mid-transfer safely; resume later without re-copying what's done
- Confirms files are actually readable at the destination afterward,
  rather than trusting a "success" that might be hiding a problem
- Clean eject with live, kernel-verified mount status

## Requirements

- A NAS running **TrueNAS SCALE** (Community Edition) with Apps enabled —
  needs the Docker Compose–based Apps system (24.10 "Electric Eel" or
  newer)
- A free **Docker Hub** account, to host the image you build (TrueNAS
  pulls it from there)
- **Docker Desktop** on a Mac or PC, to build the image
- Something USB-attached to import from — any device the kernel reports
  as `TRAN=usb`

## Permissions & security — read this before deploying

This app asks for more access than a typical container, so it's worth
understanding what it needs and why, rather than just clicking through.

**Privileged mode.** A USB drive can be plugged in at any time under an
unpredictable device name, so the container needs direct access to the
host's `/dev` to detect and mount it. That's what `privileged: true`
grants — TrueNAS's own documentation describes it plainly as giving the
container access to all devices on the host, comparable to a process
running directly on the NAS.

That access is broader than the app actually uses. In practice, the app
only ever looks at devices the kernel reports as USB-attached
(`TRAN=usb`) — your pool's internal SATA/NVMe drives report differently
and are structurally invisible to it, privileged mode or not.

**The source is always read-only.** Every mount happens with `-o ro`.
Nothing in this app can write to, modify, or delete anything on the card
or drive you're importing from.

**Imports are owned by you, not root.** Because the container runs
privileged, files it writes default to being owned by root — which can
make them undeletable over SMB depending on your dataset's ACL type. Set
`IMPORT_UID` / `IMPORT_GID` in the compose file to your own TrueNAS
user's numeric IDs (find them by running `id yourusername` in TrueNAS
Shell) and imports will be owned by you instead.

**No login, by design.** This is meant for a trusted home or office LAN.
Do not expose it to the internet.

## Setup

1. **Build and push the image**, using your own Docker Hub username:

   ```
   docker build --platform linux/amd64 -t YOUR-DOCKERHUB-USERNAME/usb-import:0.1 .
   docker push YOUR-DOCKERHUB-USERNAME/usb-import:0.1
   ```

2. **Create a destination dataset** in TrueNAS (Storage → Datasets) —
   see the important note below on choosing the right one.

3. **Copy `docker-compose.example.yml` to `docker-compose.truenas.yml`**
   and fill in your own values. That file is git-ignored on purpose, so
   your real paths and IDs are never committed:

   ```yaml
   services:
     usb-import:
       image: docker.io/YOUR-DOCKERHUB-USERNAME/usb-import:0.1
       privileged: true
       ports:
         - "8090:8080"
       volumes:
         - /dev:/dev
         - /run/udev:/run/udev:ro
         - /mnt/YOUR_POOL/YOUR_DATASET:/destinations/main
       environment:
         - IMPORT_UID=YOUR_UID
         - IMPORT_GID=YOUR_GID
         - DESTINATIONS=Friendly Name:/destinations/main
   ```

4. **Install it**: TrueNAS → Apps → Discover Apps → ⋮ (next to Custom
   App) → Install via YAML → paste the contents of your
   `docker-compose.truenas.yml` → Save.

5. Visit `http://<your-nas-ip>:8090`.

> **Important:** point each destination at an actual dataset, never at a
> parent dataset that has child datasets nested inside it. Mounting a
> parent hides its children from the container — anything written there
> lands in a layer nothing outside the container can read, and rsync
> will report success even though the files are effectively lost. If
> you're not sure, run `zfs list -r YOUR_POOL` and check whether the
> path you're pointing at has children listed underneath it.

## Using it

1. Plug in a card or drive — the list updates on its own.
2. **Mount** it (read-only).
3. Browse, sort, and select what you want to copy.
4. Name the destination subfolder (slashes create nested folders) and
   **Start import**.
5. **Eject** once it's done, and wait for confirmation before unplugging.

To move something already imported to its final location elsewhere on
the same pool, do it from TrueNAS Shell rather than dragging in Finder —
Finder routes NAS-to-NAS copies through your computer, which is slow for
anything large:

```
sudo mv /path/to/imported/folder /path/to/final/location/
```

Within one pool that's a rename — instant regardless of size.

## Updating

Bump the image tag on every rebuild (`0.2`, `0.3`, … — or whatever numbering you're already using):

```
docker build --platform linux/amd64 -t YOUR-DOCKERHUB-USERNAME/usb-import:0.2 .
docker push YOUR-DOCKERHUB-USERNAME/usb-import:0.2
```

Reusing a tag can leave Docker serving a cached image instead of
re-pulling, which means your NAS keeps running old code with no error to
say so. Change the tag in your `docker-compose.truenas.yml` to match, then
Apps → your app → Edit → paste → Save.

## Troubleshooting

- **A drive doesn't show up** — tick "Show all partitions." If it's
  still missing, run `lsblk` in TrueNAS Shell to check whether the OS
  detects it at all; if not, that's a driver-level issue this app can't
  work around.
- **Copied files vanish from Finder** — almost always the nested-dataset
  issue above. Confirm with `zfs list -r YOUR_POOL`.
- **App won't start** — Apps → your app → Logs.
- **Can't delete imported files** — check `IMPORT_UID`/`IMPORT_GID` are
  set correctly, and that your dataset's permissions allow your user
  full control.
