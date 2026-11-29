# Spine ROM Downloader

A Windows desktop app for searching Internet Archive collections linked by the [r/ROMs Megathread](https://r-roms.gitlab.io/), BlueRoms catalogs, NoPayStation PlayStation TSV catalogs, and Minerva Archive console torrents, and saving files directly to your PC. It can be used alongside [Spine](https://github.com/paperwolf2350-lab/Spine).

## Run on Windows

Download **Spine-ROM-Downloader.exe** from the [latest release](https://github.com/paperwolf2350-lab/Spine-Rom-Downloader/releases/latest) and open it on 64-bit Windows. The standalone build bundles Python and Tk — no Python installation required.

### Run from source

1. Install Python 3.11 with Tcl/Tk support.
2. Double-click `spine_rom_downloader.pyw` or run `py spine_rom_downloader.pyw` from the project folder.
3. Use the left sidebar to switch between **All Sources**, **Internet Archive**, **BlueRoms**, **NoPayStation**, or **Minerva Archive** (and any future sources), then narrow by category or platform. Search by filename, region, Title ID, or collection (`Ctrl+F`), use the filter chips, or click a column heading to sort. The list shows the first 500 matches; **Show 500 more** adds to it.
4. Select a public result (or double-click / right-click) and choose **Queue download…** to save it. Hold Ctrl or Shift to select several and queue them into one folder with a single confirmation.

### Build the .exe

Double-click `build.bat`. It installs PyInstaller and writes `dist\Spine-ROM-Downloader.exe`. Python 3.11 or newer from python.org is required.

## Catalog coverage

The app gets its collection links from the Megathread and uses Internet Archive's file listings. Locked files are marked in the results. Files inside a larger archive are searchable only if the host lists them individually.

Downloads restrict redirects to approved hosts per source, pace requests politely per domain, respect HTTP byte ranges (`Accept-Ranges` / `Range`), and verify finished files against published checksums (SHA-256, SHA-1, MD5, or CRC32) when available. The app preserves existing files at the destination. A matching checksum identifies the listed file. Download only files you have permission to obtain.

## Local catalog

On first launch the app reads each source's categories in the background. Search covers **All Sources** by default, or you can select a single source or category from the left sidebar. Later launches open the saved catalog immediately. The refresh button matches your current view: **Refresh all** updates every source, **Refresh Internet Archive** / **Refresh BlueRoms** updates only that source, and **Refresh category** updates only the selected category. **Catalog details…** groups check timestamps and listing errors by source. If a previously indexed item fails during refresh, its cached listing stays searchable. You can keep browsing while a refresh runs.

The app remembers the last confirmed download folder. Windows stores the catalog and folder preference under `%LOCALAPPDATA%\Spine ROM Downloader`. A folder from the earlier name, `Megathread ROM Browser`, is carried over on first run. If a saved file there is damaged, the app starts fresh for that file, keeps the old one as `<name>.damaged`, and tells you. Problems are written to `errors.log` in the same folder.

## BlueRoms catalogs

Select **BlueRoms** in the sidebar to browse its platforms separately from other sources, or use **All Sources** to search everything together (where the **Source** column identifies each listing). Use **Refresh BlueRoms** or **Refresh all** to update its platform catalogs. For a BlueRoms download, choose the destination folder and confirm the download. The app then looks up the file, shows transfer progress, and reports the full saved path or the reason it could not save the file. A title is listed before the app checks whether it has a supported direct file. Direct downloads support titles with one compatible direct file, and reports unavailable or ambiguous links in the app.

## NoPayStation catalogs

Select **NoPayStation** in the sidebar and choose **Refresh NoPayStation** (or **Refresh all**) to index the official PS3, PS Vita, PSP, and PSX TSV feeds over HTTPS. Packages download directly from official Sony CDN hosts (`*.dl.playstation.net`) and are verified against published **SHA-256** checksums when present. Entries that include a license key are marked **Public + RAP** (PS3/PSP) or **Public + zRIF** (PS Vita); with **Save .rap / .zrif keys** checked in the NoPayStation header, Spine writes `<Content ID>.rap` or `<Content ID>.zrif.txt` next to the saved `.pkg` without overwriting existing files.

## Minerva Archive & qBittorrent

Select **Minerva Archive** in the sidebar and choose **Refresh Minerva Archive** (or **Refresh all**) to index its curated No-Intro and Redump console libraries. Because Minerva distributes full console sets as torrents, Spine connects to your local **qBittorrent WebUI** (`Tools → Options → Web UI`) to perform **selective single-file downloads** without downloading the entire console archive:

1. Click **qBittorrent…** in the Minerva Archive header to connect (your WebUI password stays in memory only).
2. Spine automatically checks qBittorrent's **Network interface** setting and shows whether it is bound to a VPN adapter (`VPN: <name>`) or warns you if qBittorrent is set to *Any interface*.
3. When you queue a Minerva title, Spine adds the magnet with `stopCondition=MetadataReceived` and BEP-53 selective file index (`so`), sets all other files in the torrent to priority `0`, enables only your chosen ROM, and streams live progress, speed, and seed count inside Spine.

## Internet Archive sign-in

Choose **Sign in…** in the header (shown in **Internet Archive** and **All Sources** views) to connect your Internet Archive account. The app sends your credentials only to Internet Archive over HTTPS. It keeps the session in memory until you disconnect or close the app. Public downloads are available without signing in. After connecting, select a restricted result to check whether Internet Archive allows your account to download it.

## Game Boy collection ZIP

Under **Internet Archive**, the **Game Boy ZIP** category lists individual games from the No-Intro Game Boy collection when Internet Archive provides direct member links. Sign in to Internet Archive, select **Game Boy ZIP**, and choose **Refresh category** to index it. **Catalog details…** shows if the listing was unavailable. The original collection ZIP remains a separate result when Internet Archive lists it.

## Download queue and history

Select a result and choose **Queue download…**. Spine saves one file at a time. Open **Downloads…** to view progress, cancel queued or active transfers, retry failed or interrupted transfers, and see completed file paths and verification results. The app stores the most recent 100 finished entries locally.

If the connection drops during a download, the app reconnects and continues from where it stopped, and still checks the finished file as a whole. Retrying a failed download by hand starts at the beginning of the file. Before queuing, the app checks that the file is not already queued, that nothing with that name exists, and that the drive has room. BlueRoms publishes no checksums, so those files are saved unverified and the app says so.

## Shared ROM library

Use **ROM library…** to choose the parent folder your launcher scans. When a result has a known platform and its console folder exists, the download dialog starts there. For Internet Archive results the console is read from the collection and folder names, and common folder names are recognized (`psx` or `ps1`, `gc` or `gamecube`, `megadrive` or `genesis`). For ambiguous or unmatched results, the download dialog opens at the library root so you can choose the correct console folder. The app saves files in the format supplied by the source.

When you queue several files and choose the library root, each file goes into its console folder where one exists. Results whose file name already exists anywhere in the library are marked **In library** in the Access column. The match is by file name only, so a renamed or unpacked copy is not recognized.

## License

[MIT](LICENSE). The license covers this app's code only, not any files it downloads.
