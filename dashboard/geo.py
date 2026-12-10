"""Where a visitor connected from: source address and country, looked up locally.

Addresses never leave this machine. Countries come from a free country database that sits next
to the evidence (`geoip/country.csv.gz` in the runtime directory, or the file named by
HONEYPRINT_GEOIP_FILE). Without a database the dashboard still shows the address.
Fetch it with: python -m dashboard.geoip_update --runtime-dir <runtime dir>
Data format: DB-IP Lite country CSV ("first address","last address","country code").
"""
import bisect
import csv
import gzip
import ipaddress
import logging
import os
from pathlib import Path

NAMES = {
    'AD': 'Andorra', 'AE': 'United Arab Emirates', 'AF': 'Afghanistan', 'AG': 'Antigua and Barbuda',
    'AI': 'Anguilla', 'AL': 'Albania', 'AM': 'Armenia', 'AO': 'Angola', 'AQ': 'Antarctica', 'AR': 'Argentina',
    'AS': 'American Samoa', 'AT': 'Austria', 'AU': 'Australia', 'AW': 'Aruba', 'AX': 'Åland Islands',
    'AZ': 'Azerbaijan', 'BA': 'Bosnia and Herzegovina', 'BB': 'Barbados', 'BD': 'Bangladesh', 'BE': 'Belgium',
    'BF': 'Burkina Faso', 'BG': 'Bulgaria', 'BH': 'Bahrain', 'BI': 'Burundi', 'BJ': 'Benin',
    'BL': 'Saint Barthélemy', 'BM': 'Bermuda', 'BN': 'Brunei', 'BO': 'Bolivia', 'BQ': 'Caribbean Netherlands',
    'BR': 'Brazil', 'BS': 'Bahamas', 'BT': 'Bhutan', 'BW': 'Botswana', 'BY': 'Belarus', 'BZ': 'Belize',
    'CA': 'Canada', 'CC': 'Cocos Islands', 'CD': 'DR Congo', 'CF': 'Central African Republic', 'CG': 'Congo',
    'CH': 'Switzerland', 'CI': "Côte d'Ivoire", 'CK': 'Cook Islands', 'CL': 'Chile', 'CM': 'Cameroon',
    'CN': 'China', 'CO': 'Colombia', 'CR': 'Costa Rica', 'CU': 'Cuba', 'CV': 'Cape Verde', 'CW': 'Curaçao',
    'CX': 'Christmas Island', 'CY': 'Cyprus', 'CZ': 'Czechia', 'DE': 'Germany', 'DJ': 'Djibouti', 'DK': 'Denmark',
    'DM': 'Dominica', 'DO': 'Dominican Republic', 'DZ': 'Algeria', 'EC': 'Ecuador', 'EE': 'Estonia', 'EG': 'Egypt',
    'EH': 'Western Sahara', 'ER': 'Eritrea', 'ES': 'Spain', 'ET': 'Ethiopia', 'FI': 'Finland', 'FJ': 'Fiji',
    'FK': 'Falkland Islands', 'FM': 'Micronesia', 'FO': 'Faroe Islands', 'FR': 'France', 'GA': 'Gabon',
    'GB': 'United Kingdom', 'GD': 'Grenada', 'GE': 'Georgia', 'GF': 'French Guiana', 'GG': 'Guernsey',
    'GH': 'Ghana', 'GI': 'Gibraltar', 'GL': 'Greenland', 'GM': 'Gambia', 'GN': 'Guinea', 'GP': 'Guadeloupe',
    'GQ': 'Equatorial Guinea', 'GR': 'Greece', 'GT': 'Guatemala', 'GU': 'Guam', 'GW': 'Guinea-Bissau',
    'GY': 'Guyana', 'HK': 'Hong Kong', 'HN': 'Honduras', 'HR': 'Croatia', 'HT': 'Haiti', 'HU': 'Hungary',
    'ID': 'Indonesia', 'IE': 'Ireland', 'IL': 'Israel', 'IM': 'Isle of Man', 'IN': 'India',
    'IO': 'British Indian Ocean Territory', 'IQ': 'Iraq', 'IR': 'Iran', 'IS': 'Iceland', 'IT': 'Italy',
    'JE': 'Jersey', 'JM': 'Jamaica', 'JO': 'Jordan', 'JP': 'Japan', 'KE': 'Kenya', 'KG': 'Kyrgyzstan',
    'KH': 'Cambodia', 'KI': 'Kiribati', 'KM': 'Comoros', 'KN': 'Saint Kitts and Nevis', 'KP': 'North Korea',
    'KR': 'South Korea', 'KW': 'Kuwait', 'KY': 'Cayman Islands', 'KZ': 'Kazakhstan', 'LA': 'Laos', 'LB': 'Lebanon',
    'LC': 'Saint Lucia', 'LI': 'Liechtenstein', 'LK': 'Sri Lanka', 'LR': 'Liberia', 'LS': 'Lesotho',
    'LT': 'Lithuania', 'LU': 'Luxembourg', 'LV': 'Latvia', 'LY': 'Libya', 'MA': 'Morocco', 'MC': 'Monaco',
    'MD': 'Moldova', 'ME': 'Montenegro', 'MF': 'Saint Martin', 'MG': 'Madagascar', 'MH': 'Marshall Islands',
    'MK': 'North Macedonia', 'ML': 'Mali', 'MM': 'Myanmar', 'MN': 'Mongolia', 'MO': 'Macao',
    'MP': 'Northern Mariana Islands', 'MQ': 'Martinique', 'MR': 'Mauritania', 'MS': 'Montserrat', 'MT': 'Malta',
    'MU': 'Mauritius', 'MV': 'Maldives', 'MW': 'Malawi', 'MX': 'Mexico', 'MY': 'Malaysia', 'MZ': 'Mozambique',
    'NA': 'Namibia', 'NC': 'New Caledonia', 'NE': 'Niger', 'NF': 'Norfolk Island', 'NG': 'Nigeria',
    'NI': 'Nicaragua', 'NL': 'Netherlands', 'NO': 'Norway', 'NP': 'Nepal', 'NR': 'Nauru', 'NU': 'Niue',
    'NZ': 'New Zealand', 'OM': 'Oman', 'PA': 'Panama', 'PE': 'Peru', 'PF': 'French Polynesia',
    'PG': 'Papua New Guinea', 'PH': 'Philippines', 'PK': 'Pakistan', 'PL': 'Poland',
    'PM': 'Saint Pierre and Miquelon', 'PR': 'Puerto Rico', 'PS': 'Palestine', 'PT': 'Portugal', 'PW': 'Palau',
    'PY': 'Paraguay', 'QA': 'Qatar', 'RE': 'Réunion', 'RO': 'Romania', 'RS': 'Serbia', 'RU': 'Russia',
    'RW': 'Rwanda', 'SA': 'Saudi Arabia', 'SB': 'Solomon Islands', 'SC': 'Seychelles', 'SD': 'Sudan',
    'SE': 'Sweden', 'SG': 'Singapore', 'SH': 'Saint Helena', 'SI': 'Slovenia', 'SK': 'Slovakia',
    'SL': 'Sierra Leone', 'SM': 'San Marino', 'SN': 'Senegal', 'SO': 'Somalia', 'SR': 'Suriname',
    'SS': 'South Sudan', 'ST': 'São Tomé and Príncipe', 'SV': 'El Salvador', 'SX': 'Sint Maarten', 'SY': 'Syria',
    'SZ': 'Eswatini', 'TC': 'Turks and Caicos Islands', 'TD': 'Chad', 'TG': 'Togo', 'TH': 'Thailand',
    'TJ': 'Tajikistan', 'TK': 'Tokelau', 'TL': 'Timor-Leste', 'TM': 'Turkmenistan', 'TN': 'Tunisia',
    'TO': 'Tonga', 'TR': 'Türkiye', 'TT': 'Trinidad and Tobago', 'TV': 'Tuvalu', 'TW': 'Taiwan',
    'TZ': 'Tanzania', 'UA': 'Ukraine', 'UG': 'Uganda', 'US': 'United States', 'UY': 'Uruguay',
    'UZ': 'Uzbekistan', 'VA': 'Vatican City', 'VC': 'Saint Vincent and the Grenadines', 'VE': 'Venezuela',
    'VG': 'British Virgin Islands', 'VI': 'U.S. Virgin Islands', 'VN': 'Vietnam', 'VU': 'Vanuatu',
    'WF': 'Wallis and Futuna', 'WS': 'Samoa', 'XK': 'Kosovo', 'YE': 'Yemen', 'YT': 'Mayotte',
    'ZA': 'South Africa', 'ZM': 'Zambia', 'ZW': 'Zimbabwe',
}
SESSION_KEYS = ('peer', 'ip', 'client_ip')
LOG = logging.getLogger(__name__)


def address(event):
    """The remote address recorded in an event's own metadata, normalised, or ''."""
    metadata = event.get('metadata') if isinstance(event, dict) else None
    if not isinstance(metadata, dict):
        return ''
    for key in SESSION_KEYS:
        value = metadata.get(key)
        if isinstance(value, str) and value:
            try:
                ip = ipaddress.ip_address(value.strip().strip('[]'))
            except ValueError:
                continue
            if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
                ip = ip.ipv4_mapped
            return str(ip)
    return ''


class Countries:
    """Country lookup from range tables; empty when no database file is available."""

    def __init__(self, path=None):
        self.v4 = ([], [], [])
        self.v6 = ([], [], [])
        self.path = None
        if path:
            self._load(Path(path))

    @classmethod
    def find(cls, evidence_db):
        override = os.environ.get('HONEYPRINT_GEOIP_FILE')
        candidates = [Path(override)] if override else []
        base = Path(evidence_db).resolve().parent / 'geoip'
        candidates += [base / 'country.csv.gz', base / 'country.csv']
        for path in candidates:
            try:
                if path.is_file():
                    return cls(path)
            except (OSError, ValueError, EOFError, csv.Error):
                LOG.warning('Could not load the IP country database at %s', path)
        return cls()

    def _load(self, path):
        opener = gzip.open if path.suffix == '.gz' else open
        tables = {4: [], 6: []}
        with opener(path, 'rt', encoding='utf-8', newline='') as stream:
            for row in csv.reader(stream):
                if len(row) < 3 or len(row[2]) != 2:
                    continue
                try:
                    start, end = ipaddress.ip_address(row[0]), ipaddress.ip_address(row[1])
                except ValueError:
                    continue
                if start.version == end.version and int(start) <= int(end) and row[2].isascii() and row[2].isalpha():
                    tables[start.version].append((int(start), int(end), row[2].upper()))
        for version, target in ((4, 'v4'), (6, 'v6')):
            rows = sorted(tables[version])
            if any(left[1] >= right[0] for left, right in zip(rows, rows[1:])):
                raise ValueError('Overlapping country database ranges')
            setattr(self, target, ([r[0] for r in rows], [r[1] for r in rows], [r[2] for r in rows]))
        self.path = path

    @property
    def loaded(self):
        return bool(self.v4[0] or self.v6[0])

    def code(self, ip):
        try:
            parsed = ipaddress.ip_address(ip)
        except ValueError:
            return ''
        starts, ends, codes = self.v4 if parsed.version == 4 else self.v6
        index = bisect.bisect_right(starts, int(parsed)) - 1
        return codes[index] if index >= 0 and int(parsed) <= ends[index] else ''

    def locate(self, ip):
        """(country code, display name) for an address; code is '' when unknown."""
        if not ip:
            return '', ''
        try:
            parsed = ipaddress.ip_address(ip)
        except ValueError:
            return '', ''
        if parsed.is_private or parsed.is_loopback or parsed.is_link_local:
            return '', 'Local network'
        code = self.code(ip)
        return (code, NAMES.get(code, code)) if code and code != 'ZZ' else ('', '')


def session_key(event):
    return event.get('instance_id'), event.get('session_id')


def add_origin(rows, countries, sessions=None):
    """Add source_ip, country_code and country to each dashboard row (in place).

    Console commands carry no address of their own; they take the one recorded when
    their session opened. A session belongs to one instance.
    """
    sessions = {} if sessions is None else sessions
    for row in rows:
        event = row['event']
        ip = address(event)
        if ip and event.get('session_id'):
            sessions[session_key(event)] = ip
    for row in rows:
        event = row['event']
        ip = address(event) or sessions.get(session_key(event), '')
        code, name = countries.locate(ip)
        row.update(source_ip=ip, country_code=code, country=name)
    return rows
