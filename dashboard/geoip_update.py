"""Download the free DB-IP Lite country database next to the evidence.

Run: python -m dashboard.geoip_update --runtime-dir .honeyprint/quickstart
Only the database is downloaded; no address is ever sent anywhere. The data is
"IP to Country Lite" by DB-IP.com, licensed CC BY 4.0 (https://db-ip.com).
"""
import argparse
import datetime
import os
from pathlib import Path
import ssl
import sys
import tempfile
import urllib.error
import urllib.request

from dashboard.geo import Countries

URL = 'https://download.db-ip.com/free/dbip-country-lite-{year:04d}-{month:02d}.csv.gz'
MAX_BYTES = 64 * 1024 * 1024


def months(today):
    year, month = today.year, today.month
    for _ in range(3):
        yield year, month
        year, month = (year, month - 1) if month > 1 else (year - 1, 12)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime-dir', type=Path, required=True)
    parser.add_argument('--public-read', action='store_true',
                        help='Allow a separate dashboard service account to read the public country database')
    args = parser.parse_args(argv)
    folder = args.runtime_dir / 'geoip'
    folder.mkdir(parents=True, exist_ok=True)
    context = ssl.create_default_context()
    if sys.platform == 'darwin' and not ssl.get_default_verify_paths().cafile:
        context.load_verify_locations('/etc/ssl/cert.pem')
    for year, month in months(datetime.date.today()):
        url = URL.format(year=year, month=month)
        path = None
        try:
            request = urllib.request.Request(url, headers={'User-Agent': 'HoneyPrint/1.0'})
            with urllib.request.urlopen(request, timeout=60, context=context) as response, \
                    tempfile.NamedTemporaryFile(dir=folder, suffix='.gz', delete=False) as pending:
                path = Path(pending.name)
                size = 0
                while chunk := response.read(1024 * 1024):
                    size += len(chunk)
                    if size > MAX_BYTES:
                        raise ValueError('Download is larger than expected')
                    pending.write(chunk)
                pending.flush()
                os.fsync(pending.fileno())
            if not Countries(path).loaded:
                raise ValueError('No valid country ranges in the database')
            if args.public_read:
                path.chmod(0o644)
            os.replace(path, folder / 'country.csv.gz')
        except urllib.error.HTTPError as error:
            if error.code == 404:
                continue
            raise SystemExit(f'Download failed: HTTP {error.code}')
        except (OSError, ValueError, EOFError) as error:
            raise SystemExit(f'Download failed: {error}')
        finally:
            if path is not None:
                path.unlink(missing_ok=True)
        print(f'Saved {folder / "country.csv.gz"} (DB-IP Lite {year}-{month:02d}, CC BY 4.0, db-ip.com)')
        return 0
    raise SystemExit('No recent DB-IP Lite country file was found')


if __name__ == '__main__':
    main()
